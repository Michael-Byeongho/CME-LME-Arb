"""Exact-date NH Futures copper valuation input for the Streamlit app."""
import datetime as dt
import re
import unicodedata
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

BASE = "https://www.futures.co.kr"
BOARD = f"{BASE}/content/Getcontent.do?content=3000031"
SEARCH = f"{BASE}/bbs/boardSearch.do"
HOSTS = {"www.futures.co.kr", "futures.co.kr"}
MAX_BYTES = 20 * 1024 * 1024
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


class SourceError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def official(url):
    try:
        p = urlsplit(url)
        return (p.scheme == "https" and p.hostname in HOSTS and p.port in (None, 443)
                and p.username is None and p.password is None)
    except ValueError:
        return False


class NHRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not official(newurl):
            raise SourceError("REDIRECT", "NH선물 외부 또는 비보안 주소로 이동해 조회를 중단했습니다.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.hrefs.extend(v for k, v in attrs if k == "href" and v)


def filename_for(date):
    return f"LME Valuation {date:%Y%m%d}.pdf"


def normalized_filename(value):
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def attachment_url(markup, page_url, date):
    parser = Links()
    parser.feed(markup)
    candidates = {}
    for href in parser.hrefs:
        url = urljoin(page_url, href.strip())
        if not official(url):
            continue
        p = urlsplit(url)
        path = unquote(p.path).split(";", 1)[0].casefold()
        if path != "/common/bbsfiledown.do":
            continue
        fields = {}
        for k, v in parse_qsl(p.query, keep_blank_values=True):
            fields.setdefault(k.casefold(), []).append(v)
        names = fields.get("filenm", [])
        ids = fields.get("atchfileid", [])
        if (len(names) != 1 or normalized_filename(names[0]) != normalized_filename(filename_for(date))
                or len(ids) != 1 or not ids[0]):
            continue
        # Duplicate anchors for one attachment are harmless; conflicting IDs are not.
        candidates.setdefault(ids[0], urlunsplit(p._replace(fragment="")))
    if len(candidates) > 1:
        raise SourceError("AMBIGUOUS", "선택일의 LME 파일에 서로 다른 첨부 ID가 있어 조회를 중단했습니다.")
    return next(iter(candidates.values()), None)


def fetch(opener, url, stage, data=None, referer=BOARD):
    if not official(url):
        raise SourceError("URL", "검증되지 않은 NH선물 주소입니다.")
    headers = {"Referer": referer}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    try:
        with opener.open(Request(url, data=data, headers=headers), timeout=20) as response:
            final = response.geturl()
            if not official(final):
                raise SourceError("REDIRECT", "검증되지 않은 NH선물 응답 주소입니다.")
            body = response.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise SourceError("SIZE", f"NH선물 {stage} 응답이 용량 한도를 초과했습니다.")
            charset = response.headers.get_content_charset() or "utf-8"
    except HTTPError as exc:
        code = "BLOCKED" if exc.code in (401, 403) else "HTTP"
        raise SourceError(code, f"NH선물 {stage}: HTTP {exc.code}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise SourceError("NETWORK", f"NH선물 {stage}: 연결 실패 또는 시간 초과 ({type(exc).__name__})") from exc
    if body.startswith(b"%PDF-"):
        return body, final, ""
    try:
        markup = body.decode(charset, errors="replace")
    except LookupError:
        markup = body.decode("utf-8", errors="replace")
    if re.search(r"web\s+page\s+blocked|웹\s*방화벽", markup, re.I):
        raise SourceError("BLOCKED", f"NH선물 {stage}: 웹 방화벽에서 접근을 차단했습니다.")
    return body, final, markup


def download(date, opener=None):
    if opener is None:
        opener = build_opener(HTTPCookieProcessor(CookieJar()), NHRedirect())
        opener.addheaders = [("User-Agent", "CopperArbitrageDashboard/1.0")]
    _, page, board = fetch(opener, BOARD, "게시판 조회")
    url = attachment_url(board, page, date)
    if url is None:
        form = urlencode({
            "bbsId": "BBSMSTR_000000000251", "pageIndex": "1",
            "url": "content/research/KR_interestRate", "searchCnd": "0",
            "searchWrd": date.strftime("%Y%m%d"),
        }).encode("ascii")
        _, page, results = fetch(opener, SEARCH, "게시판 검색", data=form, referer=page)
        url = attachment_url(results, page, date)
    if url is None:
        raise SourceError("NOT_FOUND", f"NH선물 게시판 목록·검색에서 '{filename_for(date)}'의 확인 가능한 첨부 링크를 찾지 못했습니다.")
    data, _, _ = fetch(opener, url, "첨부 다운로드", referer=page)
    if not data.startswith(b"%PDF-"):
        raise SourceError("NOT_PDF", "NH선물 첨부 응답이 PDF가 아닙니다.")
    return data


COPPER = re.compile(r"\bLME\s+Valuation\s*[-–—:]\s*Copper\b", re.I)
ISO_DATE = re.compile(r"(?<!\d)(20\d{2})\s*[-./]\s*(\d{1,2})\s*[-./]\s*(\d{1,2})(?!\d)")
MONTH_CELL = r"(" + "|".join(MONTHS) + r")\s*[-/]?\s*(\d{2}|\d{4})"
PRICE_CELL = r"((?:\d{1,3}(?:,\d{3})+|\d{4,5})(?:\.\d+)?)"
ROW = re.compile(rf"^\s*{MONTH_CELL}\s+\$?{PRICE_CELL}(?=\s|$)", re.I)


def copper_months(pages, date):
    selected = [text for text in pages if COPPER.search(text)]
    if len(selected) != 1:
        raise SourceError("COPPER_PAGE", "PDF에서 Copper Valuation 페이지 하나를 확인할 수 없습니다.")
    text = selected[0]
    dates = set()
    for match in ISO_DATE.finditer(text):
        try:
            dates.add(dt.date(*map(int, match.groups())))
        except ValueError:
            continue
    if dates != {date}:
        raise SourceError("PDF_DATE", f"Copper 페이지의 기준일을 {date:%Y-%m-%d}로 확인할 수 없습니다.")
    result = {}
    for line in text.splitlines():
        match = ROW.match(line)
        if not match:
            continue
        month, year, raw_price = match.groups()
        key = month.title() + year[-2:]
        value = float(raw_price.replace(",", ""))
        if not 1_000 <= value <= 30_000 or (key in result and result[key] != value):
            raise SourceError("COPPER_ROWS", "Copper 월물 가격에 범위 초과 또는 중복 충돌이 있습니다.")
        result[key] = value
    if not result:
        raise SourceError("COPPER_ROWS", "Copper Valuation에서 월물 가격 행을 찾지 못했습니다.")
    serials = sorted((2000 + int(k[-2:])) * 12 + MONTHS.index(k[:3]) for k in result)
    selected_month = date.year * 12 + date.month - 1
    # Recognize the observed continuous front curve, not stray chart or spread text.
    if (len(serials) not in (12, 13) or serials[0] not in (selected_month, selected_month + 1)
            or serials != list(range(serials[0], serials[0] + len(serials)))):
        raise SourceError("COPPER_ROWS", "Copper 월물 배열이 예상 연속 구간(12~13개월)과 일치하지 않습니다.")
    return sorted(result.items(), key=lambda item: (item[0][-2:], MONTHS.index(item[0][:3])))
"""Local-only intake for PDFs manually downloaded from the NH Futures board."""
from dataclasses import dataclass
from pathlib import Path
import stat



@dataclass(frozen=True)
class FileStamp:
    size: int
    mtime_ns: int
    inode: int


def expected_path(folder, date):
    return Path(folder) / filename_for(date)


def probe(folder, date):
    path = expected_path(folder, date)
    try:
        meta = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SourceError("LOCAL_READ", "지정 폴더를 읽을 수 없습니다.") from exc
    if not stat.S_ISREG(meta.st_mode):
        raise SourceError("LOCAL_TYPE", "일반 PDF 파일만 읽습니다. 바로가기·심볼릭 링크는 지원하지 않습니다.")
    if meta.st_size > MAX_BYTES:
        raise SourceError("SIZE", "PDF가 20MB를 초과합니다.")
    return FileStamp(meta.st_size, meta.st_mtime_ns, meta.st_ino)


def read_stable(folder, date, stamp):
    if stamp is None or probe(folder, date) != stamp:
        raise SourceError("LOCAL_CHANGED", "파일이 바뀌었거나 아직 복사 중입니다.")
    try:
        with expected_path(folder, date).open("rb") as file:
            data = file.read(MAX_BYTES + 1)
    except OSError as exc:
        raise SourceError("LOCAL_READ", "PDF를 읽을 수 없습니다.") from exc
    if len(data) != stamp.size or probe(folder, date) != stamp:
        raise SourceError("LOCAL_CHANGED", "읽는 동안 파일이 바뀌었습니다. 완료 후 다시 확인합니다.")
    if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
        raise SourceError("INCOMPLETE_PDF", "완전한 PDF가 아닙니다. 다운로드 완료 후 원본을 넣어주세요.")
    return data
"""Offline preview from the exact matrix shown in Streamlit. No send logic."""
from html import escape
import re

DASHBOARD = "https://cme-lme-arb-d6pijdiukymaigycc2cfn3.streamlit.app/"


def serial(label):
    match = re.match(r"^(\d{4})-(0[1-9]|1[0-2])(?:\s|$)", str(label))
    if not match:
        raise ValueError(f"Invalid contract label: {label!r}")
    year, month = map(int, match.groups())
    return year * 12 + month


def make_preview(matrix, date, threshold=450):
    months_cme = {serial(label): col for col, label in enumerate(matrix.columns)}
    trigger = next((
        (row, months_cme[month + 2])
        for month, row in sorted((serial(label), row) for row, label in enumerate(matrix.index))
        if month + 2 in months_cme
    ), None)
    opened = trigger is not None and float(f"{matrix.iat[trigger]:.2f}") >= threshold
    subject = f"{'(!! ARB OPEN) ' if opened else ''}[LME-CME Matrix] {date:%Y%m%d}"
    title = f"LME-CME Cross-Month Net Arbitrage Matrix — {date:%Y-%m-%d}"
    style = "border:1px solid #b8c1cc;padding:6px 9px;white-space:nowrap;"
    header = lambda label: f'<th style="{style}background:#f2f5f8;">{escape(str(label)).replace(chr(10), "<br>")}</th>'
    rows = ["<tr>" + header("LME / CME ($/MT)") + "".join(map(header, matrix.columns)) + "</tr>"]
    for i, label in enumerate(matrix.index):
        cells = [header(label)]
        for value in matrix.iloc[i]:
            bg = "background:#ffe678;" if float(f"{value:.2f}") >= threshold else ""
            cells.append(f'<td style="{style}{bg}text-align:right;">${value:,.2f}</td>')
        rows.append("<tr>" + "".join(cells) + "</tr>")
    body = (f'<div>{title}</div><div>Dashboard: <a href="{DASHBOARD}">{DASHBOARD}</a></div>'
            f'<table style="border-collapse:collapse;font:13px Arial,sans-serif;margin-top:10px;">'
            f'{"".join(rows)}</table>')
    return subject, f'<!doctype html><html lang="en"><meta charset="utf-8"><title>{escape(subject)}</title><body>{body}</body></html>'
import datetime as dt
import io
import math
import os
import re
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pdfplumber
import plotly.graph_objects as go
import streamlit as st
import yfinance as yf


LB_PER_MT = 2204.62262185
MONTH_CODES = dict(zip(MONTHS, "FGHJKMNQUVXZ"))
THRESHOLD = 450


@st.fragment(run_every="5s")
def watch_local_pdf(folder, date):
    key = (str(folder), date.isoformat())
    watch = st.session_state.get("local_pdf_watch")
    if watch is None or watch["key"] != key:
        watch = {"key": key, "observed": None, "since": time.monotonic(), "ready": None}
        st.session_state["local_pdf_watch"] = watch
    try:
        stamp = probe(folder, date)
    except SourceError as exc:
        if watch["ready"] is not None:
            watch["ready"] = None
            st.rerun()
        st.error(f"[{exc.code}] {exc}")
        return
    now = time.monotonic()
    if stamp != watch["observed"]:
        watch["observed"], watch["since"] = stamp, now
        if watch["ready"] is not None:
            watch["ready"] = None
            st.rerun()
    if stamp is None:
        st.info(f"'{filename_for(date)}' 대기 중 — {folder}")
    elif watch["ready"] == stamp:
        st.caption(f"감시 중: {filename_for(date)}")
    elif now - watch["since"] >= 5:
        watch["ready"] = stamp
        st.rerun()
    else:
        st.info("파일 발견. 다운로드 또는 복사 완료를 확인하고 있습니다.")


def read_valuation(pdf, date):
    if not pdf.startswith(b"%PDF-"):
        raise SourceError("NOT_PDF", "선택한 파일이 PDF가 아닙니다.")
    try:
        with pdfplumber.open(io.BytesIO(pdf)) as doc:
            pages = [page.extract_text(x_tolerance=2) or "" for page in doc.pages]
    except Exception as exc:
        raise SourceError("PDF_READ", f"PDF 읽기 실패 ({type(exc).__name__})") from exc
    return copper_months(pages, date)


@st.cache_data(ttl=900, show_spinner=False)
def nh_valuation(date):
    # Failed downloads and failed validation return no cacheable value.
    return read_valuation(download(date), date)


def exact_close(history, date):
    if history.empty or "Close" not in history:
        return None
    dates = pd.to_datetime(history.index).date  # Use the quote's own exchange-local date.
    close = history.loc[dates == date, "Close"].dropna()
    if len(close) != 1:
        return None
    value = float(close.iloc[0])
    return value if math.isfinite(value) and value > 0 else None


@st.cache_data(ttl=900, show_spinner=False)
def cme_closes(months, date):
    rows = []
    for month in months:
        ticker = f"HG{MONTH_CODES[month[:3]]}{month[-2:]}.CMX"
        price, status = None, "선택일 데이터 없음"
        try:
            history = yf.Ticker(ticker).history(
                start=date.isoformat(), end=(date + dt.timedelta(days=1)).isoformat(),
                auto_adjust=False, timeout=10, raise_errors=True,
            )
            price = exact_close(history, date)
            if price is not None:
                status = "OK"
        except Exception as exc:
            status = type(exc).__name__
        rows.append((month, ticker, price, status))
    if not any(row[2] is not None for row in rows):
        details = ", ".join(f"{r[1]}: {r[3]}" for r in rows)
        raise SourceError("NO_CME", f"{date:%Y-%m-%d} CME 월물 종가를 확인하지 못했습니다. {details}")
    return rows


@st.cache_data(ttl=900, show_spinner=False)
def dxy_closes(date):
    try:
        history = yf.Ticker("DX-Y.NYB").history(
            start=(date - dt.timedelta(days=7)).isoformat(),
            end=(date + dt.timedelta(days=1)).isoformat(), auto_adjust=False, timeout=10,
        )
        current = exact_close(history, date)
        if current is None:
            return None, None
        previous = history.loc[pd.to_datetime(history.index).date < date, "Close"].dropna()
        return current, current - float(previous.iloc[-1]) if not previous.empty else None
    except Exception:
        return None, None


def display_cell(value):
    return f"${value:,.2f}"


def matrix_highlight(value):
    # Match the two-decimal value displayed in the table and CSV.
    if float(f"{value:.2f}") >= THRESHOLD:
        return "background-color: #ffe678; color: #111; font-weight: bold;"
    return ""


def make_matrix(df, cost):
    lme = [f"{r.Chart_Month}\n(LME ${r.LME_Price_MT:,.0f})" for r in df.itertuples()]
    cme = [f"{r.Chart_Month}\n(CME ${r.CME_Price_MT:,.0f})" for r in df.itertuples()]
    matrix = df["CME_Price_MT"].to_numpy()[None, :] - df["LME_Price_MT"].to_numpy()[:, None] - cost
    return pd.DataFrame(matrix, index=lme, columns=cme)


def forward_curve(df, date):
    months = df["Chart_Month"].tolist()
    fig = go.Figure()
    for name, field, color in [
        ("CME Close (Yahoo Finance)", "CME_Price_MT", "#2563EB"),
        ("LME Valuation", "LME_Price_MT", "#DC2626"),
    ]:
        fig.add_trace(go.Scatter(
            x=months, y=df[field], mode="lines+markers", name=name,
            line=dict(color=color, width=2), hovertemplate="$%{y:,.2f}/MT",
        ))
    # Three separate label rows stay aligned by contract month even if prices cross.
    for row in df.itertuples():
        for y, label, color in [
            (-0.19, f"CME ${row.CME_Price_MT:,.0f}", "#2563EB"),
            (-0.27, f"LME ${row.LME_Price_MT:,.0f}", "#DC2626"),
            (-0.35, f"Gross ${row.Gross_Spread_MT:,.0f}", "#15803D"),
        ]:
            fig.add_annotation(x=row.Chart_Month, y=y, xref="x", yref="paper", text=label,
                               showarrow=False, font=dict(color=color, size=16))
    fig.update_layout(
        title=f"LME vs CME Forward Curve ($/MT) — {date:%Y-%m-%d}",
        template="plotly_white", height=560, hovermode="x unified",
        xaxis=dict(type="category", categoryorder="array", categoryarray=months,
                   range=[-0.6, len(months) - 0.4], tickangle=0),
        yaxis=dict(title="Price ($/MT)", tickformat="$,.0f"),
        legend=dict(orientation="h", x=1, xanchor="right", y=1.02, yanchor="bottom"),
        margin=dict(l=76, r=26, t=95, b=155),
    )
    config = dict(displayModeBar=True, toImageButtonOptions=dict(
        format="png", filename=f"lme-cme-forward-curve-{date:%Y%m%d}",
        width=max(1000, 120 * len(months) + 105), height=560, scale=2,
    ))
    return fig, config


def main():
    st.set_page_config(page_title="Copper Arbitrage Dashboard", layout="wide")
    st.title("📈 LME vs CME Copper Arbitrage Calculator")
    st.caption("선택일의 NH선물 LME Copper Valuation과 Yahoo Finance CME Close를 비교합니다. 이전 날짜로 대체하지 않습니다.")
    today = dt.datetime.now(ZoneInfo("Asia/Seoul")).date()
    # Default to the preceding weekday; the mailing workflow still sets its own exact date.
    default_date = today - dt.timedelta(days=1)
    while default_date.weekday() >= 5:
        default_date -= dt.timedelta(days=1)
    date = st.date_input("📅 분석 기준일", value=default_date, max_value=today)
    local_config = os.environ.get("NH_LME_INBOX", "").strip()
    local_folder = Path(local_config).expanduser().resolve() if local_config else None
    with st.sidebar:
        st.header("⚙️ 계산 조건")
        st.caption(f"분석 기준일: {date:%Y-%m-%d}")
        cost = st.number_input("총 비용 ($/MT)", min_value=0.0, value=0.0, step=1.0)
        st.caption("Net Spread = Gross Spread − 총 비용")
        manual_pdf = st.file_uploader("공식 NH선물 PDF 직접 선택 (선택일과 동일해야 함)", type="pdf")

    if manual_pdf is None and local_folder is not None:
        if not local_folder.is_dir():
            st.error("NH_LME_INBOX로 지정한 폴더가 없습니다. 아래 실행 안내대로 폴더를 만들어주세요.")
            return
        watch_local_pdf(local_folder, date)
        ready = st.session_state["local_pdf_watch"]["ready"]
        if ready is None:
            return

    try:
        with st.spinner(f"{date:%Y-%m-%d} NH선물 Copper Valuation 확인 중..."):
            if manual_pdf is not None:
                if not re.fullmatch(re.escape(filename_for(date)), manual_pdf.name, re.I):
                    raise SourceError("FILENAME", f"'{filename_for(date)}' 원본 파일을 선택하세요.")
                valuation = read_valuation(manual_pdf.getvalue(), date)
            elif local_folder is not None:
                valuation = read_valuation(read_stable(local_folder, date, ready), date)
            else:
                valuation = nh_valuation(date)
        st.success(f"{filename_for(date)}: Copper 월물 {len(valuation)}개 및 PDF 기준일 확인")
        with st.spinner(f"{date:%Y-%m-%d} CME Close 조회 중..."):
            closes = cme_closes(tuple(month for month, _ in valuation), date)
    except SourceError as exc:
        st.error(f"[{exc.code}] {exc}")
        st.stop()

    df = pd.DataFrame(valuation, columns=["Month", "LME_Price_MT"]).merge(
        pd.DataFrame(closes, columns=["Month", "CME_Ticker", "CME_Price_lb", "CME_Status"]),
        on="Month", how="left", validate="one_to_one",
    )
    missing = df[df["CME_Price_lb"].isna()]
    if not missing.empty:
        summary = ", ".join(f"{r.Month} ({r.CME_Ticker}: {r.CME_Status})" for r in missing.itertuples())
        st.warning(f"선택일 CME 종가를 확인하지 못해 제외한 월물: {summary}")
    df = df.dropna(subset=["CME_Price_lb"]).copy()
    df["Chart_Month"] = df["Month"].map(lambda month: f"20{month[-2:]}-{MONTHS.index(month[:3]) + 1:02d}")
    df["CME_Price_MT"] = df["CME_Price_lb"] * LB_PER_MT
    df["Gross_Spread_MT"] = df["CME_Price_MT"] - df["LME_Price_MT"]
    df["Total_Cost_MT"] = cost
    df["Net_Spread_MT"] = df["Gross_Spread_MT"] - cost

    st.subheader("💡 Market Context & Key Indicators")
    a, b, c = st.columns(3)
    best = df.loc[df["Net_Spread_MT"].idxmax()]
    a.metric(f"🔥 최대 Net Spread ({best.Chart_Month})", f"${best.Net_Spread_MT:,.1f}/MT",
             "LONG LME / SHORT CME" if best.Net_Spread_MT > 0 else "NO TRADE")
    b.metric("📊 평균 동일 월물 Gross Spread", f"${df['Gross_Spread_MT'].mean():,.1f}/MT")
    dxy, change = dxy_closes(date)
    c.metric("💵 DXY Close (Yahoo Finance)", f"{dxy:.2f}" if dxy is not None else "선택일 데이터 없음",
             delta=f"{change:+.2f} vs 직전 관측일" if change is not None else None, delta_color="inverse")

    st.divider()
    st.subheader(f"📋 Price & Spread Table — {date:%Y-%m-%d}")
    columns = ["Month", "LME_Price_MT", "CME_Price_lb", "CME_Price_MT",
               "Gross_Spread_MT", "Total_Cost_MT", "Net_Spread_MT"]
    fmt = {k: ("${:,.4f}" if k == "CME_Price_lb" else "${:,.2f}") for k in columns[1:]}
    st.dataframe(df[columns].style.format(fmt), width="stretch", hide_index=True)

    st.divider()
    st.subheader("📊 LME vs CME Forward Curve ($/MT)")
    fig, config = forward_curve(df, date)
    st.plotly_chart(fig, width="stretch", config=config, key="forward_curve")

    st.divider()
    st.subheader("🧮 Cross-Month Net Arbitrage Matrix ($/MT)")
    st.caption(f"보고서 기준일: {date:%Y-%m-%d} · 총 비용: {display_cell(cost)}/MT")
    st.markdown("세로축 LME · 가로축 CME · **CME − LME − 총 비용** · 표시값 $450/MT 이상 노란색")
    matrix = make_matrix(df, cost)
    st.dataframe(matrix.style.format(display_cell).map(matrix_highlight), width="stretch")
    displayed_matrix = matrix.map(display_cell)
    st.download_button("Cross-Month Net Arbitrage Matrix CSV 다운로드",
                       data=displayed_matrix.to_csv(index_label="LME / CME ($/MT)").encode("utf-8-sig"),
                       file_name=f"lme-cme-matrix-{date:%Y%m%d}.csv", mime="text/csv", on_click="ignore")
    subject, html = make_preview(matrix, date, THRESHOLD)
    st.caption(f"메일 제목 미리보기: {subject} · 자동 발송하지 않음")
    st.download_button("메일 본문 HTML 다운로드 (매트릭스)", data=html.encode("utf-8"),
                       file_name=f"lme-cme-mail-preview-{date:%Y%m%d}.html",
                       mime="text/html", on_click="ignore")
    st.caption("참고용. CME는 Yahoo Finance Close이며 공식 Settlement가 아닙니다.")


if __name__ == "__main__":
    main()
