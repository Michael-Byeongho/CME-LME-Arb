import datetime as dt
import io
import math
import re
import unicodedata
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

import pandas as pd
import pdfplumber
import plotly.graph_objects as go
import streamlit as st
import yfinance as yf


LB_PER_MT = 2204.62262185
ARB_THRESHOLD = 450
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
CME_CODES = dict(zip(MONTHS, "FGHJKMNQUVXZ"))

NH_BASE = "https://www.futures.co.kr"
NH_BOARD = f"{NH_BASE}/content/Getcontent.do?content=3000031"
NH_SEARCH = f"{NH_BASE}/bbs/boardSearch.do"
NH_HOSTS = {"www.futures.co.kr", "futures.co.kr"}
MAX_PDF_BYTES = 20 * 1024 * 1024


class SourceError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def filename_for(date):
    return f"LME Valuation {date:%Y%m%d}.pdf"


def official_nh_url(url):
    try:
        p = urlsplit(url)
        return (
            p.scheme == "https"
            and p.hostname in NH_HOSTS
            and p.port in (None, 443)
            and p.username is None
            and p.password is None
        )
    except ValueError:
        return False


class NHRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not official_nh_url(newurl):
            raise SourceError("REDIRECT", "검증되지 않은 주소로 이동해 NH선물 조회를 중단했습니다.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class AttachmentLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.hrefs.extend(value for key, value in attrs if key == "href" and value)


def normalize_filename(name):
    return " ".join(unicodedata.normalize("NFKC", name).split()).casefold()


def find_attachment(markup, page_url, date):
    parser = AttachmentLinks()
    parser.feed(markup)
    candidates = {}

    for href in parser.hrefs:
        url = urljoin(page_url, href.strip())
        if not official_nh_url(url):
            continue

        parts = urlsplit(url)
        path = unquote(parts.path).split(";", 1)[0].casefold()
        if path != "/common/bbsfiledown.do":
            continue

        fields = {}
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            fields.setdefault(key.casefold(), []).append(value)

        names = fields.get("filenm", [])
        ids = fields.get("atchfileid", [])
        if (
            len(names) == 1
            and normalize_filename(names[0]) == normalize_filename(filename_for(date))
            and len(ids) == 1
            and ids[0]
        ):
            candidates.setdefault(ids[0], urlunsplit(parts._replace(fragment="")))

    if len(candidates) > 1:
        raise SourceError("AMBIGUOUS", "같은 날짜의 LME PDF에 서로 다른 첨부 ID가 확인됐습니다.")

    return next(iter(candidates.values()), None)


def fetch_nh(opener, url, stage, data=None, referer=NH_BOARD):
    if not official_nh_url(url):
        raise SourceError("URL", "검증되지 않은 NH선물 주소입니다.")

    headers = {"Referer": referer}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"

    try:
        request = Request(url, data=data, headers=headers)
        with opener.open(request, timeout=20) as response:
            final_url = response.geturl()
            if not official_nh_url(final_url):
                raise SourceError("REDIRECT", "검증되지 않은 NH선물 응답 주소입니다.")
            body = response.read(MAX_PDF_BYTES + 1)
            charset = response.headers.get_content_charset() or "utf-8"
    except HTTPError as exc:
        code = "BLOCKED" if exc.code in (401, 403) else "HTTP"
        raise SourceError(code, f"NH선물 {stage}: HTTP {exc.code}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise SourceError("NETWORK", f"NH선물 {stage}: 연결 실패 또는 시간 초과") from exc

    if len(body) > MAX_PDF_BYTES:
        raise SourceError("SIZE", f"NH선물 {stage}: 응답 용량 한도를 초과했습니다.")

    if body.startswith(b"%PDF-"):
        return body, final_url, ""

    try:
        markup = body.decode(charset, errors="replace")
    except LookupError:
        markup = body.decode("utf-8", errors="replace")

    if re.search(r"web\s+page\s+blocked|웹\s*방화벽", markup, re.IGNORECASE):
        raise SourceError("BLOCKED", f"NH선물 {stage}: 웹 방화벽에서 접근을 차단했습니다.")

    return body, final_url, markup


def download_nh_pdf(date):
    # 게시판 진입, 검색, 다운로드에 같은 세션을 사용한다.
    opener = build_opener(HTTPCookieProcessor(CookieJar()), NHRedirect())
    opener.addheaders = [("User-Agent", "CopperArbitrageDashboard/1.0")]

    _, page_url, markup = fetch_nh(opener, NH_BOARD, "게시판 조회")
    attachment = find_attachment(markup, page_url, date)

    if attachment is None:
        form = urlencode({
            "bbsId": "BBSMSTR_000000000251",
            "pageIndex": "1",
            "url": "content/research/KR_interestRate",
            "searchCnd": "0",
            "searchWrd": date.strftime("%Y%m%d"),
        }).encode("ascii")
        _, page_url, markup = fetch_nh(
            opener, NH_SEARCH, "게시판 검색", data=form, referer=page_url
        )
        attachment = find_attachment(markup, page_url, date)

    if attachment is None:
        raise SourceError(
            "NOT_FOUND",
            f"NH선물 게시판과 검색 결과에서 '{filename_for(date)}'의 첨부 링크를 확인하지 못했습니다.",
        )

    body, _, _ = fetch_nh(opener, attachment, "첨부 다운로드", referer=page_url)
    if not body.startswith(b"%PDF-"):
        raise SourceError("NOT_PDF", "NH선물 첨부 응답이 PDF가 아닙니다.")

    return body


COPPER_TITLE = re.compile(r"\bLME\s+Valuation\s*[-–—:]\s*Copper\b", re.I)
PDF_DATE = re.compile(r"(?<!\d)(20\d{2})\s*[-./]\s*(\d{1,2})\s*[-./]\s*(\d{1,2})(?!\d)")
MONTH_PATTERN = "|".join(MONTHS)
PRICE_ROW = re.compile(
    rf"^\s*({MONTH_PATTERN})\s*[-/]?\s*(\d{{2}}|\d{{4}})\s+"
    r"\$?((?:\d{1,3}(?:,\d{3})+|\d{4,5})(?:\.\d+)?)(?=\s|$)",
    re.I,
)


def read_copper_valuation(pdf_bytes, date):
    if len(pdf_bytes) > MAX_PDF_BYTES or not pdf_bytes.startswith(b"%PDF-"):
        raise SourceError("NOT_PDF", "PDF 형식 또는 파일 용량을 확인하세요.")

    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            pages = [page.extract_text(x_tolerance=2) or "" for page in pdf.pages]
    except Exception as exc:
        raise SourceError("PDF_READ", f"PDF 읽기 실패: {type(exc).__name__}") from exc

    copper_pages = [page for page in pages if COPPER_TITLE.search(page)]
    if len(copper_pages) != 1:
        raise SourceError("COPPER_PAGE", "PDF에서 Copper Valuation 페이지 하나를 확인하지 못했습니다.")

    text = copper_pages[0]
    report_dates = set()
    for match in PDF_DATE.finditer(text):
        try:
            report_dates.add(dt.date(*map(int, match.groups())))
        except ValueError:
            continue

    if report_dates != {date}:
        raise SourceError("PDF_DATE", f"Copper 페이지가 선택일 {date:%Y-%m-%d}과 일치하지 않습니다.")

    prices = {}
    for line in text.splitlines():
        match = PRICE_ROW.match(line)
        if not match:
            continue
        month, year, raw_price = match.groups()
        month = month.title() + year[-2:]
        price = float(raw_price.replace(",", ""))
        if not 1_000 <= price <= 30_000 or (month in prices and prices[month] != price):
            raise SourceError("COPPER_ROWS", "Copper 월물 가격의 범위 또는 중복을 확인하세요.")
        prices[month] = price

    def month_number(month):
        return (2000 + int(month[-2:])) * 12 + MONTHS.index(month[:3])

    ordered = sorted(prices, key=month_number)
    serials = [month_number(month) for month in ordered]
    selected_month = date.year * 12 + date.month - 1

    if (
        len(serials) not in (12, 13)
        or serials[0] not in (selected_month, selected_month + 1)
        or serials != list(range(serials[0], serials[0] + len(serials)))
    ):
        raise SourceError(
            "COPPER_ROWS",
            "Copper 월물이 예상 연속 구간(12~13개월)과 일치하지 않습니다. 원본 PDF 형식을 확인하세요.",
        )

    return [(month, prices[month]) for month in ordered]


@st.cache_data(ttl=900, show_spinner=False)
def load_nh_valuation(date):
    # 미발견·차단·날짜 불일치는 예외로 처리해 성공 데이터처럼 캐시하지 않는다.
    return read_copper_valuation(download_nh_pdf(date), date)


def exact_close(history, date):
    if history.empty or "Close" not in history:
        return None
    dates = pd.to_datetime(history.index).date
    values = history.loc[dates == date, "Close"].dropna()
    if len(values) != 1:
        return None
    value = float(values.iloc[0])
    return value if math.isfinite(value) and value > 0 else None


@st.cache_data(ttl=900, show_spinner=False)
def load_cme_closes(months, date):
    rows = []
    for month in months:
        ticker = f"HG{CME_CODES[month[:3]]}{month[-2:]}.CMX"
        price = None
        status = "선택일 데이터 없음"
        try:
            history = yf.Ticker(ticker).history(
                start=date.isoformat(),
                end=(date + dt.timedelta(days=1)).isoformat(),
                auto_adjust=False,
                timeout=10,
                raise_errors=True,
            )
            price = exact_close(history, date)
            if price is not None:
                status = "OK"
        except Exception as exc:
            status = type(exc).__name__

        rows.append((month, ticker, price, status))

    if not any(row[2] is not None for row in rows):
        details = ", ".join(f"{r[1]}: {r[3]}" for r in rows)
        raise SourceError("NO_CME", f"{date:%Y-%m-%d} CME 월물 종가 미확인: {details}")

    return rows


@st.cache_data(ttl=900, show_spinner=False)
def load_dxy(date):
    try:
        history = yf.Ticker("DX-Y.NYB").history(
            start=(date - dt.timedelta(days=7)).isoformat(),
            end=(date + dt.timedelta(days=1)).isoformat(),
            auto_adjust=False,
            timeout=10,
        )
        current = exact_close(history, date)
        if current is None:
            return None, None
        previous = history.loc[pd.to_datetime(history.index).date < date, "Close"].dropna()
        return current, current - float(previous.iloc[-1]) if not previous.empty else None
    except Exception:
        return None, None


def display_price(value):
    return f"${value:,.2f}"


def matrix_style(value):
    if float(f"{value:.2f}") >= ARB_THRESHOLD:
        return "background-color:#ffe678;color:#111;font-weight:bold;"
    return ""


def show_matrix(df, date, cost):
    lme_labels = [f"{r.Chart_Month}\n(LME ${r.LME_Price_MT:,.0f})" for r in df.itertuples()]
    cme_labels = [f"{r.Chart_Month}\n(CME ${r.CME_Price_MT:,.0f})" for r in df.itertuples()]
    values = (
        df["CME_Price_MT"].to_numpy()[None, :]
        - df["LME_Price_MT"].to_numpy()[:, None]
        - cost
    )
    matrix = pd.DataFrame(values, index=lme_labels, columns=cme_labels)

    st.subheader("🧮 Cross-Month Net Arbitrage Matrix ($/MT)")
    st.caption(f"보고서 기준일: {date:%Y-%m-%d} · 총 비용: {display_price(cost)}/MT")
    st.markdown("세로축 LME · 가로축 CME · **CME − LME − 총 비용** · 표시값 $450/MT 이상 노란색")
    st.dataframe(matrix.style.format(display_price).map(matrix_style), width="stretch")

    csv_bytes = matrix.map(display_price).to_csv(index_label="LME / CME ($/MT)").encode("utf-8-sig")
    st.download_button(
        "Cross-Month Net Arbitrage Matrix CSV 다운로드",
        data=csv_bytes,
        file_name=f"lme-cme-matrix-{date:%Y%m%d}.csv",
        mime="text/csv",
        on_click="ignore",
    )


def show_forward_curve(df, date):
    months = df["Chart_Month"].tolist()
    fig = go.Figure()

    for name, field, color in [
        ("CME Close (Yahoo Finance)", "CME_Price_MT", "#2563EB"),
        ("LME Valuation", "LME_Price_MT", "#DC2626"),
    ]:
        fig.add_trace(go.Scatter(
            x=months,
            y=df[field],
            mode="lines+markers",
            name=name,
            line=dict(color=color, width=2),
            hovertemplate="$%{y:,.2f}/MT",
        ))

    # 월물별 CME, LME, Gross를 별도 줄로 배치한다.
    for row in df.itertuples():
        labels = [
            (-0.19, f"CME ${row.CME_Price_MT:,.0f}", "#2563EB"),
            (-0.27, f"LME ${row.LME_Price_MT:,.0f}", "#DC2626"),
            (-0.35, f"Gross ${row.Gross_Spread_MT:,.0f}", "#15803D"),
        ]
        for y, label, color in labels:
            fig.add_annotation(
                x=row.Chart_Month, y=y, xref="x", yref="paper",
                text=label, showarrow=False, font=dict(color=color, size=16),
            )

    fig.update_layout(
        title=f"LME vs CME Forward Curve ($/MT) — {date:%Y-%m-%d}",
        template="plotly_white",
        height=560,
        hovermode="x unified",
        xaxis=dict(
            type="category", categoryorder="array", categoryarray=months,
            range=[-0.6, len(months) - 0.4], tickangle=0,
        ),
        yaxis=dict(title="Price ($/MT)", tickformat="$,.0f"),
        legend=dict(orientation="h", x=1, xanchor="right", y=1.02, yanchor="bottom"),
        margin=dict(l=76, r=26, t=95, b=155),
    )

    st.subheader("📊 LME vs CME Forward Curve ($/MT)")
    st.plotly_chart(
        fig,
        width="stretch",
        key="forward_curve",
        config={
            "displayModeBar": True,
            "toImageButtonOptions": {
                "format": "png",
                "filename": f"lme-cme-forward-curve-{date:%Y%m%d}",
                "width": max(1000, 120 * len(months) + 105),
                "height": 560,
                "scale": 2,
            },
        },
    )


def main():
    st.set_page_config(page_title="Copper Arbitrage Dashboard", layout="wide")
    st.title("📈 LME vs CME Copper Arbitrage Calculator")
    st.caption("선택일의 NH선물 LME Copper Valuation과 Yahoo Finance CME Close를 비교합니다.")

    today = dt.datetime.now(ZoneInfo("Asia/Seoul")).date()
    default_date = today - dt.timedelta(days=1)
    while default_date.weekday() >= 5:
        default_date -= dt.timedelta(days=1)

    date = st.date_input("📅 분석 기준일", value=default_date, max_value=today)

    with st.sidebar:
        st.header("⚙️ 계산 조건")
        st.caption(f"분석 기준일: {date:%Y-%m-%d}")
        cost = st.number_input("총 비용 ($/MT)", min_value=0.0, value=0.0, step=1.0)
        st.caption("Net Spread = Gross Spread − 총 비용")
        upload = st.file_uploader("공식 NH선물 PDF 직접 선택 (선택일과 동일해야 함)", type="pdf")

    try:
        with st.spinner(f"{date:%Y-%m-%d} NH선물 Copper Valuation 확인 중..."):
            if upload is None:
                valuation = load_nh_valuation(date)
            else:
                if normalize_filename(upload.name) != normalize_filename(filename_for(date)):
                    raise SourceError("FILENAME", f"'{filename_for(date)}' 원본 파일을 선택하세요.")
                valuation = read_copper_valuation(upload.getvalue(), date)

        st.success(f"{filename_for(date)}: Copper 월물 {len(valuation)}개 및 원본 PDF 기준일 확인")
        with st.spinner(f"{date:%Y-%m-%d} CME Close 조회 중..."):
            closes = load_cme_closes(tuple(month for month, _ in valuation), date)

    except SourceError as exc:
        st.error(f"[{exc.code}] {exc}")
        st.stop()

    df = pd.DataFrame(valuation, columns=["Month", "LME_Price_MT"]).merge(
        pd.DataFrame(closes, columns=["Month", "CME_Ticker", "CME_Price_lb", "CME_Status"]),
        on="Month", how="left", validate="one_to_one",
    )

    missing = df[df["CME_Price_lb"].isna()]
    if not missing.empty:
        details = ", ".join(f"{r.Month} ({r.CME_Ticker}: {r.CME_Status})" for r in missing.itertuples())
        st.warning(f"선택일 CME 종가를 확인하지 못해 제외한 월물: {details}")

    df = df.dropna(subset=["CME_Price_lb"]).copy()
    df["Chart_Month"] = df["Month"].map(
        lambda month: f"20{month[-2:]}-{MONTHS.index(month[:3]) + 1:02d}"
    )
    df["CME_Price_MT"] = df["CME_Price_lb"] * LB_PER_MT
    df["Gross_Spread_MT"] = df["CME_Price_MT"] - df["LME_Price_MT"]
    df["Total_Cost_MT"] = cost
    df["Net_Spread_MT"] = df["Gross_Spread_MT"] - cost

    st.subheader("💡 Market Context & Key Indicators")
    first, second, third = st.columns(3)
    best = df.loc[df["Net_Spread_MT"].idxmax()]
    first.metric(
        f"🔥 최대 Net Spread ({best.Chart_Month})",
        f"${best.Net_Spread_MT:,.1f}/MT",
        "LONG LME / SHORT CME" if best.Net_Spread_MT > 0 else "NO TRADE",
    )
    second.metric("📊 평균 동일 월물 Gross Spread", f"${df['Gross_Spread_MT'].mean():,.1f}/MT")
    dxy, change = load_dxy(date)
    third.metric(
        "💵 DXY Close (Yahoo Finance)",
        f"{dxy:.2f}" if dxy is not None else "선택일 데이터 없음",
        delta=f"{change:+.2f} vs 직전 관측일" if change is not None else None,
        delta_color="inverse",
    )

    st.divider()
    st.subheader(f"📋 Price & Spread Table — {date:%Y-%m-%d}")
    columns = [
        "Month", "LME_Price_MT", "CME_Price_lb", "CME_Price_MT",
        "Gross_Spread_MT", "Total_Cost_MT", "Net_Spread_MT",
    ]
    formats = {column: "${:,.4f}" if column == "CME_Price_lb" else "${:,.2f}" for column in columns[1:]}
    st.dataframe(df[columns].style.format(formats), width="stretch", hide_index=True)

    st.divider()
    show_forward_curve(df, date)
    st.divider()
    show_matrix(df, date, cost)
    st.caption("참고용. CME 데이터는 Yahoo Finance Close이며 공식 Settlement가 아닙니다.")


if __name__ == "__main__":
    main()