import argparse
import datetime as dt
import html
import io
import os
import re
import smtplib
from email.message import EmailMessage
from http.cookiejar import CookieJar
from urllib.parse import urlencode, urljoin
from urllib.request import HTTPCookieProcessor, Request, build_opener

import pandas as pd
import pdfplumber
import yfinance as yf


LB_PER_MT = 2204.62262185
VALID_PRICE_MIN = 1_000.0
VALID_PRICE_MAX = 30_000.0

NH_BASE_URL = "https://www.futures.co.kr"
NH_METAL_BOARD_URL = f"{NH_BASE_URL}/content/Getcontent.do?content=3000031"
NH_BOARD_SEARCH_URL = f"{NH_BASE_URL}/bbs/boardSearch.do"
NH_METAL_BBS_ID = "BBSMSTR_000000000251"

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("GMAIL_USER") or os.getenv("SMTP_USER")
SMTP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD") or os.getenv("SMTP_PASSWORD")
TO_EMAIL = os.getenv("TO_EMAIL")
CC_EMAIL = os.getenv("CC_EMAIL", "")
FROM_NAME = os.getenv("FROM_NAME", "CME-LME Arb Bot")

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
    match = re.fullmatch(
        r"\s*([A-Za-z]{3})[\s\-/]?(\d{2}|\d{4})\s*",
        str(raw_month),
    )
    if not match:
        return None

    month_name = MONTH_LOOKUP.get(match.group(1).upper())
    if month_name is None:
        return None

    return f"{month_name}{match.group(2)[-2:]}"


def create_nh_opener():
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


def open_nh_url(opener, url, data=None, timeout=30):
    request = Request(
        url,
        data=data,
        headers={
            "Referer": NH_METAL_BOARD_URL,
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    with opener.open(request, timeout=timeout) as response:
        return response.read()


def find_nh_lme_pdf_url(target_date):
    date_key = target_date.strftime("%Y%m%d")
    target_filename = f"LME Valuation {date_key}.pdf"

    opener = create_nh_opener()
    open_nh_url(opener, NH_METAL_BOARD_URL)

    form_data = urlencode(
        {
            "bbsId": NH_METAL_BBS_ID,
            "pageIndex": "1",
            "url": "content/research/KR_interestRate",
            "searchCnd": "0",
            "searchWrd": date_key,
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


def download_nh_lme_pdf(target_date):
    pdf_url, filename = find_nh_lme_pdf_url(target_date)
    if pdf_url is None:
        raise FileNotFoundError(f"NH선물 게시판에서 {filename} 첨부파일을 찾지 못했습니다.")

    opener = create_nh_opener()
    pdf_bytes = open_nh_url(opener, pdf_url)
    if not pdf_bytes.startswith(b"%PDF"):
        raise ValueError("NH선물에서 받은 파일이 PDF 형식이 아닙니다.")

    return pdf_bytes, filename, pdf_url


def extract_lme_from_pdf(pdf_bytes):
    rows = []
    seen = set()

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        text = "\n".join(page.extract_text() or "" for page in pdf.pages)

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


def get_cme_ticker(month_str):
    month = normalize_month(month_str)
    if month is None:
        return None

    month_code = MONTH_CODES[month[:3]]
    year = month[-2:]
    return f"HG{month_code}{year}.CMX"


def load_cme_data(months, target_date):
    start_date = target_date.strftime("%Y-%m-%d")
    end_date = (target_date + dt.timedelta(days=1)).strftime("%Y-%m-%d")
    rows = []

    for month in months:
        ticker = get_cme_ticker(month)
        close_price = None
        status = "OK"

        if ticker is None:
            status = "Invalid month"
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
                    status = "No data on selected date"
            except Exception as exc:
                status = f"{type(exc).__name__}"

        rows.append(
            {
                "Month": month,
                "CME_Ticker": ticker,
                "CME_Price_lb": close_price,
                "CME_Status": status,
            }
        )

    return pd.DataFrame(rows)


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


def previous_calendar_date(today=None):
    today = today or dt.date.today()
    return today - dt.timedelta(days=1)


def format_money(value, decimals=2):
    if pd.isna(value):
        return "-"
    return f"${value:,.{decimals}f}"


def make_html_report(df_arb, df_valid, target_date, nh_filename, nh_pdf_url):
    if df_valid.empty:
        best_text = "CME DATA N/A"
        best_signal = "NO DATA"
    else:
        best_row = df_valid.loc[df_valid["Net_Spread_MT"].idxmax()]
        best_text = f"{best_row['Month']} {format_money(best_row['Net_Spread_MT'], 1)}/MT"
        best_signal = best_row["Signal"]

    display = df_arb[
        [
            "Month",
            "LME_Price_MT",
            "CME_Ticker",
            "CME_Price_lb",
            "CME_Price_MT",
            "Gross_Spread_MT",
            "Total_Cost_MT",
            "Net_Spread_MT",
            "Signal",
            "CME_Status",
        ]
    ].copy()

    for column in [
        "LME_Price_MT",
        "CME_Price_MT",
        "Gross_Spread_MT",
        "Total_Cost_MT",
        "Net_Spread_MT",
    ]:
        display[column] = display[column].map(lambda value: format_money(value, 2))
    display["CME_Price_lb"] = display["CME_Price_lb"].map(
        lambda value: format_money(value, 4)
    )

    table_html = display.to_html(index=False, escape=False, border=0)

    return f"""
<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    body {{ font-family: Arial, 'Malgun Gothic', sans-serif; color: #111827; }}
    .wrap {{ max-width: 1080px; margin: 0 auto; }}
    .kpi {{ display: inline-block; padding: 12px 16px; margin: 8px 8px 16px 0;
            border: 1px solid #e5e7eb; border-radius: 8px; }}
    .label {{ color: #6b7280; font-size: 12px; }}
    .value {{ font-size: 20px; font-weight: 700; margin-top: 4px; }}
    table {{ border-collapse: collapse; width: 100%; font-size: 12px; }}
    th {{ background: #f3f4f6; text-align: right; padding: 8px; }}
    td {{ border-top: 1px solid #e5e7eb; text-align: right; padding: 8px; }}
    th:first-child, td:first-child {{ text-align: left; }}
    .note {{ color: #6b7280; font-size: 12px; line-height: 1.5; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h2>CME-LME Copper Arbitrage Report - {target_date:%Y-%m-%d}</h2>
    <div class="kpi">
      <div class="label">Best Net Spread</div>
      <div class="value">{best_text}</div>
    </div>
    <div class="kpi">
      <div class="label">Signal</div>
      <div class="value">{best_signal}</div>
    </div>
    <div class="kpi">
      <div class="label">NH Source</div>
      <div class="value">{html.escape(nh_filename)}</div>
    </div>
    <p class="note">
      NH PDF: <a href="{html.escape(nh_pdf_url)}">{html.escape(nh_pdf_url)}</a><br>
      CME 값은 Yahoo Finance Close 기준이며 CME 공식 Settlement와 같다고 보장할 수 없습니다.
      선택일 데이터가 없을 경우 과거 가격으로 자동 대체하지 않았습니다.
    </p>
    {table_html}
    <p class="note">
      본 계산은 참고용입니다. 실제 거래 전 CME 공식 Settlement, LME 가격 기준,
      환산계수, Rollback 및 전체 실행비용을 브로커·거래소 자료로 확인하세요.
    </p>
  </div>
</body>
</html>
"""


def send_email(subject, html_body, text_body):
    if not SMTP_USER or not SMTP_PASSWORD:
        raise ValueError("GMAIL_USER/GMAIL_APP_PASSWORD 또는 SMTP_USER/SMTP_PASSWORD 환경변수가 비어 있습니다.")
    if not TO_EMAIL:
        raise ValueError("TO_EMAIL 환경변수가 비어 있습니다.")

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = f"{FROM_NAME} <{SMTP_USER}>"
    message["To"] = TO_EMAIL
    if CC_EMAIL:
        message["Cc"] = CC_EMAIL
    message.set_content(text_body)
    message.add_alternative(html_body, subtype="html")

    recipients = [addr.strip() for addr in TO_EMAIL.split(",") if addr.strip()]
    recipients += [addr.strip() for addr in CC_EMAIL.split(",") if addr.strip()]

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
        smtp.starttls()
        smtp.login(SMTP_USER, SMTP_PASSWORD)
        smtp.send_message(message, to_addrs=recipients)


def run_report(target_date, total_cost_mt, send=True, output_html=None):
    pdf_bytes, nh_filename, nh_pdf_url = download_nh_lme_pdf(target_date)
    df_lme = extract_lme_from_pdf(pdf_bytes)
    if df_lme.empty:
        raise ValueError("NH선물 PDF에서 유효한 LME 월물 가격을 찾지 못했습니다.")

    df_cme = load_cme_data(tuple(df_lme["Month"]), target_date)
    df_arb = build_arbitrage_table(df_lme, df_cme, total_cost_mt)
    df_valid = df_arb.dropna(
        subset=["LME_Price_MT", "CME_Price_lb", "CME_Price_MT"]
    ).copy()

    html_body = make_html_report(
        df_arb,
        df_valid,
        target_date,
        nh_filename,
        nh_pdf_url,
    )

    if df_valid.empty:
        subject = f"[LME Arb] {target_date:%Y%m%d} | CME DATA N/A"
    else:
        best_row = df_valid.loc[df_valid["Net_Spread_MT"].idxmax()]
        subject = (
            f"[LME Arb] {target_date:%Y%m%d} | "
            f"BEST {best_row['Month']} ${best_row['Net_Spread_MT']:,.1f}/MT"
        )

    text_body = (
        f"CME-LME Copper Arbitrage Report {target_date:%Y-%m-%d}\n"
        f"NH Source: {nh_filename}\n"
        f"NH PDF: {nh_pdf_url}\n"
        "HTML 메일 본문에서 표를 확인하세요.\n"
    )
    if output_html:
        with open(output_html, "w", encoding="utf-8") as file:
            file.write(html_body)

    if send:
        send_email(subject, html_body, text_body)

    return subject


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--date",
        help="분석 기준일. 미입력 시 실행일의 전일자를 사용한다. 예: 2026-07-23",
    )
    parser.add_argument(
        "--total-cost",
        type=float,
        default=float(os.getenv("TOTAL_COST_MT", "0")),
        help="총 비용($/MT). 미입력 시 TOTAL_COST_MT 환경변수 또는 0.",
    )
    parser.add_argument(
        "--no-send",
        action="store_true",
        help="메일을 보내지 않고 데이터 수집/계산만 테스트한다.",
    )
    parser.add_argument(
        "--output-html",
        help="HTML 리포트를 저장할 경로. 예: report.html",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    target_date = (
        dt.datetime.strptime(args.date, "%Y-%m-%d").date()
        if args.date
        else previous_calendar_date()
    )
    subject = run_report(
        target_date,
        args.total_cost,
        send=not args.no_send,
        output_html=args.output_html,
    )
    action = "built" if args.no_send else "sent"
    print(f"{action}: {subject}")


if __name__ == "__main__":
    main()
