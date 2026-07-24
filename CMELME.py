import datetime as dt
import html
import io
import re
from http.cookiejar import CookieJar
from urllib.parse import urlencode, urljoin
from urllib.request import HTTPCookieProcessor, Request, build_opener

import pandas as pd
import pdfplumber
import plotly.graph_objects as go
import streamlit as st
import yfinance as yf


st.set_page_config(page_title="Copper Arbitrage Dashboard", layout="wide")

LB_PER_MT = 2204.62262185
VALID_PRICE_MIN = 1_000.0
VALID_PRICE_MAX = 30_000.0
NH_BASE_URL = "https://www.futures.co.kr"
NH_METAL_BOARD_URL = f"{NH_BASE_URL}/content/Getcontent.do?content=3000031"
NH_BOARD_SEARCH_URL = f"{NH_BASE_URL}/bbs/boardSearch.do"
NH_METAL_BBS_ID = "BBSMSTR_000000000251"

MONTH_CODES = {
    "Jan": "F",
    "Feb": "G",
    "Mar": "H",
    "Apr": "J",
    "May": "K",
    "Jun": "M",
    "Jul": "N",
    "Aug": "Q",
    "Sep": "U",
    "Oct": "V",
    "Nov": "X",
    "Dec": "Z",
}

MONTH_LOOKUP = {month.upper(): month for month in MONTH_CODES}


def normalize_month(raw_month):
    """Jul26, JUL-26, Jul 26 형식을 Jul26으로 통일한다."""
    match = re.fullmatch(
        r"\s*([A-Za-z]{3})[\s\-/]?(\d{2}|\d{4})\s*",
        str(raw_month),
    )
    if not match:
        return None

    month_name = MONTH_LOOKUP.get(match.group(1).upper())
    if month_name is None:
        return None

    year = match.group(2)[-2:]
    return f"{month_name}{year}"


def extract_lme_from_pdf(uploaded_file):
    """
    LME Valuation PDF 전체 페이지에서 월물과 가격을 추출한다.
    가격 범위를 적용해 날짜·수량 등 다른 숫자가 가격으로 들어오는 것을 줄인다.
    """
    rows = []
    seen = set()

    if hasattr(uploaded_file, "seek"):
        uploaded_file.seek(0)

    with pdfplumber.open(uploaded_file) as pdf:
        texts = [(page.extract_text() or "") for page in pdf.pages]

    text = "\n".join(texts)
    if not text.strip():
        return pd.DataFrame(columns=["Month", "LME_Price_MT"])

    pattern = re.compile(
        r"(?i)\b([A-Z]{3}[\s\-/]?(?:\d{2}|\d{4}))\b"
        r"[^\d]{0,20}"
        r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{4,5}(?:\.\d+)?)"
    )

    for raw_month, raw_price in pattern.findall(text):
        month = normalize_month(raw_month)
        if month is None or month in seen:
            continue

        try:
            price = float(raw_price.replace(",", ""))
        except ValueError:
            continue

        if VALID_PRICE_MIN <= price <= VALID_PRICE_MAX:
            rows.append({"Month": month, "LME_Price_MT": price})
            seen.add(month)

    result = pd.DataFrame(rows, columns=["Month", "LME_Price_MT"])
    if result.empty:
        return result

    result["Date"] = pd.to_datetime(result["Month"], format="%b%y", errors="coerce")
    result = result.dropna(subset=["Date"]).sort_values("Date")
    return result.drop(columns="Date").reset_index(drop=True)


def create_nh_opener():
    """NH선물 사이트 세션 쿠키를 유지하는 opener를 만든다."""
    cookie_jar = CookieJar()
    opener = build_opener(HTTPCookieProcessor(cookie_jar))
    opener.addheaders = [
        (
            "User-Agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0 Safari/537.36",
        )
    ]
    return opener


def open_nh_url(opener, url, data=None, timeout=25):
    headers = {
        "Referer": NH_METAL_BOARD_URL,
        "Content-Type": "application/x-www-form-urlencoded",
    }
    request = Request(url, data=data, headers=headers)
    with opener.open(request, timeout=timeout) as response:
        return response.read()


def find_nh_lme_pdf_url(target_date):
    """선택 날짜의 NH선물 LME Valuation PDF 첨부 링크를 찾는다."""
    date_key = target_date.strftime("%Y%m%d")
    target_filename = f"LME Valuation {date_key}.pdf"
    search_keyword = date_key

    opener = create_nh_opener()

    # NH 게시판은 검색 URL만 바로 호출하면 500이 날 수 있어
    # 먼저 목록 페이지를 열어 세션 쿠키를 받은 뒤 검색한다.
    open_nh_url(opener, NH_METAL_BOARD_URL)

    form_data = urlencode(
        {
            "bbsId": NH_METAL_BBS_ID,
            "pageIndex": "1",
            "url": "content/research/KR_interestRate",
            "searchCnd": "0",
            "searchWrd": search_keyword,
        }
    ).encode("utf-8")
    html_text = open_nh_url(opener, NH_BOARD_SEARCH_URL, data=form_data).decode(
        "utf-8",
        errors="replace",
    )

    link_pattern = re.compile(
        r'href="([^"]*BbsFileDown\.do[^"]*FileNm='
        + re.escape(target_filename).replace(r"\ ", r"(?:\+|%20)")
        + r'[^"]*)"',
        re.IGNORECASE,
    )
    match = link_pattern.search(html_text)
    if not match:
        return None, target_filename

    href = html.unescape(match.group(1))
    return urljoin(NH_BASE_URL, href), target_filename


@st.cache_data(ttl=900, show_spinner=False)
def download_nh_lme_pdf(target_date):
    """선택 날짜의 NH선물 LME Valuation PDF를 다운로드한다."""
    pdf_url, filename = find_nh_lme_pdf_url(target_date)
    if pdf_url is None:
        return None, filename, None

    opener = create_nh_opener()
    pdf_bytes = open_nh_url(opener, pdf_url, timeout=30)
    if not pdf_bytes.startswith(b"%PDF"):
        raise ValueError("Downloaded file is not a PDF")

    return pdf_bytes, filename, pdf_url


def get_cme_ticker(month_str):
    month = normalize_month(month_str)
    if month is None:
        return None

    month_code = MONTH_CODES[month[:3]]
    year = month[-2:]
    return f"HG{month_code}{year}.CMX"


@st.cache_data(ttl=900, show_spinner=False)
def load_cme_data(months, target_date):
    """
    선택일의 CME/COMEX Close만 조회한다.
    데이터가 없을 때 이전 영업일 가격으로 자동 대체하지 않는다.
    """
    start_date = target_date.strftime("%Y-%m-%d")
    end_date = (target_date + dt.timedelta(days=1)).strftime("%Y-%m-%d")
    rows = []

    for month in months:
        ticker = get_cme_ticker(month)
        close_price = None
        error_message = None

        if ticker is None:
            error_message = "Invalid month"
        else:
            try:
                hist = yf.Ticker(ticker).history(
                    start=start_date,
                    end=end_date,
                    auto_adjust=False,
                )
                if not hist.empty and pd.notna(hist["Close"].iloc[0]):
                    close_price = float(hist["Close"].iloc[0])
                else:
                    error_message = "No data on selected date"
            except Exception as exc:
                error_message = f"{type(exc).__name__}"

        rows.append(
            {
                "Month": month,
                "CME_Ticker": ticker,
                "CME_Price_lb": close_price,
                "CME_Status": error_message or "OK",
            }
        )

    return pd.DataFrame(rows)


@st.cache_data(ttl=900, show_spinner=False)
def load_dxy_exact_date(target_date):
    """선택일 DXY Close와 바로 전 관측일 값을 반환한다."""
    start_date = (target_date - dt.timedelta(days=7)).strftime("%Y-%m-%d")
    end_date = (target_date + dt.timedelta(days=1)).strftime("%Y-%m-%d")

    try:
        history = yf.Ticker("DX-Y.NYB").history(
            start=start_date,
            end=end_date,
            auto_adjust=False,
        )
    except Exception:
        return None

    if history.empty:
        return None

    history = history.copy()
    history.index = pd.to_datetime(history.index)
    exact_rows = history[history.index.date == target_date]
    if exact_rows.empty:
        return None

    current = float(exact_rows["Close"].iloc[-1])
    previous_rows = history[history.index.date < target_date]
    previous = (
        float(previous_rows["Close"].iloc[-1])
        if not previous_rows.empty
        else None
    )
    return {
        "current": current,
        "previous": previous,
        "series": history["Close"],
    }


def draw_sparkline(series, color):
    fig = go.Figure(
        go.Scatter(
            y=list(series),
            mode="lines",
            line={"color": color, "width": 3},
        )
    )
    fig.update_layout(
        height=70,
        margin={"l": 0, "r": 0, "t": 5, "b": 5},
        xaxis={"showgrid": False, "showticklabels": False, "zeroline": False},
        yaxis={"showgrid": False, "showticklabels": False, "zeroline": False},
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        hovermode=False,
        showlegend=False,
    )
    return fig


def spread_style(value):
    try:
        if value > 0:
            return "background-color: rgba(255, 193, 7, 0.30); color: #111111;"
        if value < 0:
            return "background-color: rgba(244, 67, 54, 0.12); color: #111111;"
        return "background-color: rgba(158, 158, 158, 0.12); color: #111111;"
    except (TypeError, ValueError):
        return ""


def matrix_spread_style(value):
    """Cross-Month Matrix에서 표시값이 $450/MT 이상인 셀만 강조한다."""
    try:
        if value >= 450:
            return (
                "background-color: rgba(255, 193, 7, 0.45); "
                "color: #111111; font-weight: bold;"
            )
        return ""
    except (TypeError, ValueError):
        return ""


def apply_map_compat(styler, function, subset=None):
    """pandas 구버전과 신버전의 Styler API를 모두 지원한다."""
    if hasattr(styler, "map"):
        return styler.map(function, subset=subset)
    return styler.applymap(function, subset=subset)


def build_arbitrage_table(df_lme, df_cme, total_cost_mt):
    df = pd.merge(df_lme, df_cme, on="Month", how="left")
    df["Date"] = pd.to_datetime(df["Month"], format="%b%y", errors="coerce")
    df = df.dropna(subset=["Date"]).sort_values("Date").reset_index(drop=True)
    df["Chart_Month"] = df["Date"].dt.strftime("%Y-%m")
    df["CME_Price_MT"] = df["CME_Price_lb"] * LB_PER_MT
    df["Gross_Spread_MT"] = df["CME_Price_MT"] - df["LME_Price_MT"]
    df["Total_Cost_MT"] = float(total_cost_mt)
    df["Net_Spread_MT"] = df["Gross_Spread_MT"] - df["Total_Cost_MT"]
    df["Signal"] = df["Net_Spread_MT"].apply(
        lambda value: (
            "LONG LME / SHORT CME"
            if pd.notna(value) and value > 0
            else ("NO TRADE" if pd.notna(value) else "NO DATA")
        )
    )
    return df


def show_price_table(df_valid):
    display_columns = [
        "Month",
        "LME_Price_MT",
        "CME_Price_lb",
        "CME_Price_MT",
        "Gross_Spread_MT",
        "Total_Cost_MT",
        "Net_Spread_MT",
    ]
    table = df_valid[display_columns].copy()
    styler = table.style.format(
        {
            "LME_Price_MT": "${:,.2f}",
            "CME_Price_lb": "${:,.4f}",
            "CME_Price_MT": "${:,.2f}",
            "Gross_Spread_MT": "${:,.2f}",
            "Total_Cost_MT": "${:,.2f}",
            "Net_Spread_MT": "${:,.2f}",
        }
    )
    styler = apply_map_compat(
        styler,
        spread_style,
        subset=["Gross_Spread_MT", "Net_Spread_MT"],
    )
    st.dataframe(styler, use_container_width=True, hide_index=True)


def show_forward_curve(df_valid):
    fig = go.Figure()

    fig.add_trace(
        go.Scatter(
            x=df_valid["Chart_Month"],
            y=df_valid["CME_Price_MT"],
            mode="lines+markers+text",
            name="CME Close (Yahoo Finance)",
            line={"color": "#2563EB", "width": 2},
            text=df_valid["CME_Price_MT"].map(lambda value: f"${value:,.0f}"),
            textposition="top center",
            textfont={"color": "#2563EB"},
        )
    )
    fig.add_trace(
        go.Scatter(
            x=df_valid["Chart_Month"],
            y=df_valid["LME_Price_MT"],
            mode="lines+markers+text",
            name="LME Valuation",
            line={"color": "#DC2626", "width": 2},
            text=df_valid["LME_Price_MT"].map(lambda value: f"${value:,.0f}"),
            textposition="bottom center",
            textfont={"color": "#DC2626"},
        )
    )

    middle = (df_valid["CME_Price_MT"] + df_valid["LME_Price_MT"]) / 2
    fig.add_trace(
        go.Scatter(
            x=df_valid["Chart_Month"],
            y=middle,
            mode="text",
            text=df_valid["Gross_Spread_MT"].map(
                lambda value: f"Gross ${value:,.0f}"
            ),
            textposition="middle center",
            textfont={"color": "#15803D", "size": 12},
            showlegend=False,
            hoverinfo="skip",
        )
    )

    y_min = df_valid[["LME_Price_MT", "CME_Price_MT"]].min().min()
    y_max = df_valid[["LME_Price_MT", "CME_Price_MT"]].max().max()
    margin = max((y_max - y_min) * 0.10, 100.0)

    fig.update_layout(
        hovermode="x unified",
        yaxis={
            "title": "Price ($/MT)",
            "range": [y_min - margin, y_max + margin],
            "tickformat": "$,.0f",
        },
        legend={
            "orientation": "h",
            "yanchor": "bottom",
            "y": 1.02,
            "xanchor": "right",
            "x": 1,
        },
        margin={"t": 55},
    )
    st.plotly_chart(fig, use_container_width=True)


def show_cross_month_matrix(df_valid, total_cost_mt):
    lme_labels = df_valid.apply(
        lambda row: (
            f"{row['Chart_Month']}\n"
            f"(LME ${row['LME_Price_MT']:,.0f})"
        ),
        axis=1,
    ).tolist()
    cme_labels = df_valid.apply(
        lambda row: (
            f"{row['Chart_Month']}\n"
            f"(CME ${row['CME_Price_MT']:,.0f})"
        ),
        axis=1,
    ).tolist()

    matrix = []
    for _, lme_row in df_valid.iterrows():
        matrix.append(
            [
                cme_row["CME_Price_MT"]
                - lme_row["LME_Price_MT"]
                - total_cost_mt
                for _, cme_row in df_valid.iterrows()
            ]
        )

    df_matrix = pd.DataFrame(matrix, index=lme_labels, columns=cme_labels)
    styler = df_matrix.style.format("${:,.2f}")
    styler = apply_map_compat(styler, matrix_spread_style)
    st.dataframe(styler, use_container_width=True)


st.title("📈 LME vs CME Copper Arbitrage Calculator")
st.caption(
    "선택 날짜의 NH선물 LME Valuation PDF와 CME/COMEX Close를 자동 조회해 "
    "Gross 및 비용 차감 후 Net Spread를 계산합니다."
)

target_date = st.date_input(
    "📅 분석 기준일",
    value=dt.date.today(),
    help=(
        "선택한 날짜의 NH선물 LME Valuation PDF와 CME 종가를 자동으로 조회합니다. "
        "데이터가 없더라도 과거 가격으로 자동 대체하지 않습니다."
    ),
)

with st.sidebar:
    st.header("⚙️ 계산 조건")
    st.caption(f"분석 기준일: {target_date:%Y-%m-%d}")
    total_cost_mt = st.number_input(
        "총 비용 ($/MT)",
        min_value=0.0,
        value=0.0,
        step=1.0,
        help=(
            "Rollback, 운임, 금융비용, 보험, 하역비 등 "
            "아비트라지 실행비용의 합계를 입력하세요."
        ),
    )
    st.caption("Net Spread = Gross Spread − 총 비용")

try:
    with st.spinner(f"{target_date:%Y-%m-%d} NH선물 LME Valuation PDF를 다운로드하는 중입니다..."):
        pdf_bytes, nh_filename, nh_pdf_url = download_nh_lme_pdf(target_date)
except Exception as exc:
    st.error(f"NH선물 자료를 다운로드하지 못했습니다: {type(exc).__name__}")
    st.caption(
        "NH선물 사이트 접속 제한, 게시판 구조 변경, 또는 해당 날짜 자료 미게시가 원인일 수 있습니다."
    )
    st.stop()

if pdf_bytes is None:
    st.error(
        f"NH선물 게시판에서 '{nh_filename}' 첨부파일을 찾지 못했습니다. "
        "해당 날짜의 일일금속시황 & LME Valuation 게시글이 올라왔는지 확인하세요."
    )
    st.stop()

try:
    with st.spinner("NH선물 PDF에서 LME 월물 가격을 추출하는 중입니다..."):
        df_lme = extract_lme_from_pdf(io.BytesIO(pdf_bytes))
except Exception as exc:
    st.error(f"PDF를 읽지 못했습니다: {type(exc).__name__}")
    st.stop()

if df_lme.empty:
    st.error(
        "NH선물 PDF에서 유효한 LME 월물 가격을 찾지 못했습니다. "
        "PDF 양식이 변경되었는지 확인하세요."
    )
    st.stop()

st.success(f"{nh_filename}에서 LME 월물 {len(df_lme)}개를 추출했습니다.")
if nh_pdf_url:
    st.caption(f"NH선물 원본 PDF: {nh_pdf_url}")

with st.spinner(f"{target_date:%Y-%m-%d} CME 데이터를 조회하는 중입니다..."):
    df_cme = load_cme_data(tuple(df_lme["Month"]), target_date)

df_arb = build_arbitrage_table(df_lme, df_cme, total_cost_mt)
df_valid = df_arb.dropna(
    subset=["LME_Price_MT", "CME_Price_lb", "CME_Price_MT"]
).copy()

missing_rows = df_arb[df_arb["CME_Price_lb"].isna()]
if not missing_rows.empty:
    missing_text = ", ".join(
        f"{row.Month} ({row.CME_Ticker or 'Invalid ticker'})"
        for row in missing_rows.itertuples()
    )
    st.warning(
        f"선택일 CME 종가가 없는 월물: {missing_text}. "
        "이전 영업일 가격으로 대체하지 않았습니다."
    )

if df_valid.empty:
    st.error(
        f"{target_date:%Y-%m-%d}에 사용 가능한 CME 월물 종가가 없어 "
        "아비트라지 계산을 중단했습니다."
    )
    st.stop()

st.divider()
st.subheader("💡 Market Context & Key Indicators")

kpi1, kpi2, kpi3 = st.columns(3)

with kpi1:
    best_row = df_valid.loc[df_valid["Net_Spread_MT"].idxmax()]
    st.metric(
        label=f"🔥 최대 Net Spread ({best_row['Chart_Month']})",
        value=f"${best_row['Net_Spread_MT']:,.1f}/MT",
        delta=best_row["Signal"],
        help="동일 월물 기준 비용 차감 후 가장 큰 Net Spread입니다.",
    )
    st.plotly_chart(
        draw_sparkline(df_valid["Net_Spread_MT"], "#F59E0B"),
        config={"displayModeBar": False},
        use_container_width=True,
    )

with kpi2:
    average_gross = df_valid["Gross_Spread_MT"].mean()
    st.metric(
        label="📊 평균 동일 월물 Gross Spread",
        value=f"${average_gross:,.1f}/MT",
        help="유효한 동일 월물 CME−LME Gross Spread의 단순 평균입니다.",
    )
    st.plotly_chart(
        draw_sparkline(df_valid["CME_Price_MT"], "#2563EB"),
        config={"displayModeBar": False},
        use_container_width=True,
    )

with kpi3:
    dxy = load_dxy_exact_date(target_date)
    if dxy is None:
        st.metric(
            label="💵 DXY Close",
            value="선택일 데이터 없음",
            help="이전 날짜의 DXY 값으로 자동 대체하지 않았습니다.",
        )
    else:
        change = (
            dxy["current"] - dxy["previous"]
            if dxy["previous"] is not None
            else None
        )
        st.metric(
            label="💵 DXY Close (Yahoo Finance)",
            value=f"{dxy['current']:.2f}",
            delta=None if change is None else f"{change:+.2f} vs 직전 관측일",
            delta_color="inverse",
        )
        st.plotly_chart(
            draw_sparkline(dxy["series"], "#6B7280"),
            config={"displayModeBar": False},
            use_container_width=True,
        )

st.divider()
st.subheader(f"📋 Price & Spread Table — {target_date:%Y-%m-%d}")
st.caption(
    "CME 값은 Yahoo Finance의 Close이며 실제 가격은 브로커를 통해 quote 받으세요"
)
show_price_table(df_valid)

st.divider()
st.subheader("📊 LME vs CME Forward Curve ($/MT)")
show_forward_curve(df_valid)

st.divider()
st.subheader("🧮 Cross-Month Net Arbitrage Matrix ($/MT)")
st.markdown(
    "세로축은 LME 월물, 가로축은 CME 월물입니다. "
    "각 셀은 **CME − LME − 총 비용**이며, 450이상 부분에 노란색으로 표시합니다. "
)
show_cross_month_matrix(df_valid, total_cost_mt)

st.divider()
st.caption(
    "본 계산은 참고용입니다. 실제 거래 전 CME 공식 Settlement, "
    "LME 가격 기준, 환산계수, Rollback 및 전체 실행비용을 브로커·거래소 자료로 확인하세요."
)
