import email
import html
import imaplib
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import contextmanager, closing
from email.header import decode_header
from pathlib import Path

import fitz  # PyMuPDF
import requests

LOG = logging.getLogger("rlists")
POLL_INTERVAL = 10
RETRY_INTERVAL = 30
MAX_RETRY_INTERVAL = 300
IMAP_TIMEOUT = 30
TELEGRAM_TIMEOUT = (10, 60)


def load_config():
    with open("config.json", encoding="utf-8") as f:
        config = json.load(f)
    for key in ("email", "password", "folder", "bot_token", "chat_id"):
        if key not in config or not str(config[key] or "").strip():
            raise ValueError(f"Не заполнен параметр {key}")
    return config


class MailboxError(imaplib.IMAP4.error):
    """An IMAP error with a safe, credential-free diagnostic."""


def check_imap(result, command):
    status, data = result
    if status != "OK":
        raise MailboxError(f"Ошибка IMAP: {command}")
    return data


@contextmanager
def connect_mail(config):
    mail = imaplib.IMAP4_SSL("imap.mail.ru", 993, timeout=IMAP_TIMEOUT)
    try:
        try:
            check_imap(mail.login(config["email"], config["password"]), "LOGIN")
        except imaplib.IMAP4.error:
            raise MailboxError("Не удалось войти в IMAP (LOGIN)") from None
        # imaplib expects an IMAP mailbox name, as in the previous config.
        folder = config["folder"]
        if not (folder.startswith('"') and folder.endswith('"')):
            folder = '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'
        check_imap(mail.select(folder), "SELECT")
        yield mail
    finally:
        try:
            # CLOSE may expunge deleted emails; LOGOUT does not.
            mail.logout()
        except (OSError, imaplib.IMAP4.error):
            LOG.warning("Не удалось штатно закрыть соединение IMAP")
            try:
                mail.shutdown()
            except (OSError, imaplib.IMAP4.error):
                pass


def get_uidvalidity(mail):
    _, data = mail.response("UIDVALIDITY")
    if not data or not isinstance(data[0], bytes) or not data[0].isdigit():
        raise MailboxError("IMAP не вернул UIDVALIDITY")
    return data[0].decode("ascii")


def find_unread_emails(mail):
    data = check_imap(mail.uid("SEARCH", None, "UNSEEN"), "UID SEARCH")
    if not data or not isinstance(data[0], bytes):
        raise MailboxError("Некорректный результат UID SEARCH")
    return data[0].split()


def fetch_email(mail, uid):
    # Unlike RFC822, BODY.PEEK does not set the Seen flag.
    data = check_imap(mail.uid("FETCH", uid, "(BODY.PEEK[])"), "UID FETCH")
    for item in data:
        if isinstance(item, tuple) and isinstance(item[1], bytes):
            return email.message_from_bytes(item[1])
    raise MailboxError("IMAP не вернул тело письма")


def mark_seen(mail, uid):
    check_imap(mail.uid("STORE", uid, "+FLAGS.SILENT", r"(\Seen)"), "UID STORE")


def decode_mime_str(value):
    if not value:
        return ""
    try:
        fragments = decode_header(value)
    except (ValueError, email.errors.HeaderParseError):
        return str(value)
    result = []
    for fragment, encoding in fragments:
        if isinstance(fragment, bytes):
            try:
                fragment = fragment.decode(encoding or "utf-8", errors="replace")
            except LookupError:
                fragment = fragment.decode("utf-8", errors="replace")
        result.append(fragment)
    return "".join(result)


def extract_pdf_from_msg(msg, original_subject):
    for part in msg.walk():
        if part.is_multipart():
            continue
        filename = decode_mime_str(part.get_filename())
        if part.get_content_type() != "application/pdf" and not filename.lower().endswith(".pdf"):
            continue
        pdf = part.get_payload(decode=True)
        if not pdf:
            continue
        match = re.search(r"(0[1-9]|1[0-2])\D(\d{2,4})", original_subject)
        suffix = "unknown"
        if match:
            month, year = match.groups()
            if len(year) == 2:
                year = "20" + year
            suffix = f"{month}.{year}"
        return f"rlist_{suffix}.pdf", pdf
    return None


def extract_sum_from_line(words_sorted):
    candidate_words = [text for _, text in words_sorted[-3:]]
    cleaned = re.sub(r"[^\d\.\-]", "", "".join(candidate_words)).strip(".")
    if not cleaned:
        return None
    if cleaned.count(".") > 1:
        parts = cleaned.split(".")
        cleaned = parts[0] + "." + "".join(parts[1:])
    if re.fullmatch(r"-?\d+\.?\d*", cleaned):
        return cleaned
    return None


def extract_amount(pdf):
    # Keep the existing pay-slip extraction algorithm, but always close the PDF.
    to_pay = None
    with fitz.open(stream=pdf, filetype="pdf") as doc:
        for page in doc:
            lines = {}
            for word in page.get_text("words"):
                x0, y0, text = word[0], word[1], word[4]
                lines.setdefault(round(y0, -1), []).append((x0, text))
            for y in sorted(lines):
                words_sorted = sorted(lines[y], key=lambda word: word[0])
                line = " ".join(text.strip() for _, text in words_sorted)
                if "РАБОТНИКУ:" in line:
                    amount = extract_sum_from_line(words_sorted)
                    if amount is not None:
                        to_pay = amount
    return to_pay


def convert_month_to_text(subject):
    months = {
        "01": "Январь", "02": "Февраль", "03": "Март", "04": "Апрель",
        "05": "Май", "06": "Июнь", "07": "Июль", "08": "Август",
        "09": "Сентябрь", "10": "Октябрь", "11": "Ноябрь", "12": "Декабрь",
    }
    match = re.search(r"(0[1-9]|1[0-2])\D(\d{2,4})", subject)
    if match:
        month, year = match.groups()
        if len(year) == 2:
            year = "20" + year
        return f"{months[month]} {year}"
    return subject


class DeliveryError(Exception):
    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


def send_to_telegram(config, readable_subject, to_pay, filename, pdf):
    # A single bot API call prevents partial delivery (text sent, PDF failed).
    subject = html.escape(readable_subject[:500])
    amount = html.escape((to_pay or "—")[:100])
    caption = (
        f"📊 Расчетный лист за <b>{subject}</b>\n"
        f"<tg-spoiler>    К ВЫПЛАТЕ:              {amount}</tg-spoiler>"
    )
    url = f"https://api.telegram.org/bot{config['bot_token']}/sendDocument"
    try:
        response = requests.post(
            url,
            data={"chat_id": config["chat_id"], "caption": caption, "parse_mode": "HTML"},
            files={"document": (filename, pdf, "application/pdf")},
            timeout=TELEGRAM_TIMEOUT,
        )
    except requests.RequestException as exc:
        # requests exceptions can contain the URL with the bot token.
        raise DeliveryError(f"Сетевая ошибка Telegram: {type(exc).__name__}") from None

    try:
        result = response.json()
    except ValueError:
        result = {}
    if response.status_code == 200 and isinstance(result, dict) and result.get("ok") is True:
        return
    delay = RETRY_INTERVAL if response.status_code == 429 else 0
    if isinstance(result, dict):
        parameters = result.get("parameters")
        if isinstance(parameters, dict):
            retry_after = parameters.get("retry_after")
            if type(retry_after) is int and retry_after > 0:
                delay = retry_after
    raise DeliveryError(f"Telegram не подтвердил отправку (HTTP {response.status_code})", delay)


class DeliveryStore:
    """Remember confirmed deliveries across container restarts and IMAP errors."""

    def __init__(self, db):
        self.db = db
        with self.db:
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS delivered (
                    account TEXT NOT NULL, folder TEXT NOT NULL,
                    uidvalidity TEXT NOT NULL, uid TEXT NOT NULL,
                    PRIMARY KEY (account, folder, uidvalidity, uid)
                )
            """)

    def contains(self, key):
        return self.db.execute(
            "SELECT 1 FROM delivered WHERE account=? AND folder=? AND uidvalidity=? AND uid=?",
            key,
        ).fetchone() is not None

    def remember(self, key):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO delivered VALUES (?, ?, ?, ?)", key)


class Poller:
    def __init__(self, config, delivered):
        self.config = config
        self.delivered = delivered
        self.skipped = set()
        self.retries = {}
        self.telegram_retry_at = 0

    def poll(self):
        with connect_mail(self.config) as mail:
            self.process_mailbox(mail)

    def process_mailbox(self, mail):
        scope = (self.config["email"], self.config["folder"], get_uidvalidity(mail))
        uids = find_unread_emails(mail)
        keys = {(*scope, uid.decode("ascii")) for uid in uids}
        # Discard transient state for emails that are no longer unread, or when
        # UIDVALIDITY has changed.
        self.skipped.intersection_update(keys)
        self.retries = {key: value for key, value in self.retries.items() if key in keys}

        for uid in uids:
            key = (*scope, uid.decode("ascii"))
            if self.delivered.contains(key):
                # If STORE failed after Telegram succeeded, retry only STORE.
                mark_seen(mail, uid)
                self.retries.pop(key, None)
                continue
            if key in self.skipped:
                continue
            attempts, next_attempt = self.retries.get(key, (0, 0))
            if time.monotonic() < max(next_attempt, self.telegram_retry_at):
                continue
            msg = fetch_email(mail, uid)
            try:
                subject = decode_mime_str(msg["Subject"])
                attachment = extract_pdf_from_msg(msg, subject)
            except Exception as exc:
                self.defer(key, attempts, f"Ошибка обработки письма: {type(exc).__name__}")
                continue
            if not attachment:
                # Leave unrelated emails unread, but do not fetch them every poll.
                self.skipped.add(key)
                self.retries.pop(key, None)
                LOG.info("UID %s: PDF не найден, письмо оставлено непрочитанным", key[-1])
                continue
            filename, pdf = attachment
            try:
                amount = extract_amount(pdf)
            except Exception as exc:
                # A password-protected or malformed document must not stop other mail.
                LOG.warning("UID %s: не удалось извлечь сумму (%s)", key[-1], type(exc).__name__)
                amount = None
            try:
                send_to_telegram(self.config, convert_month_to_text(subject) or "Без темы",
                                 amount, filename, pdf)
            except DeliveryError as exc:
                self.defer(key, attempts, str(exc), exc.retry_after)
                if exc.retry_after:
                    self.telegram_retry_at = time.monotonic() + exc.retry_after
                continue
            # Commit the successful delivery before touching IMAP flags.
            self.delivered.remember(key)
            self.retries.pop(key, None)
            mark_seen(mail, uid)
            LOG.info("UID %s: PDF отправлен, письмо отмечено прочитанным", key[-1])

    def defer(self, key, attempts, reason, retry_after=0):
        delay = max(retry_after, min(RETRY_INTERVAL * 2 ** min(attempts, 4), MAX_RETRY_INTERVAL))
        self.retries[key] = (attempts + 1, time.monotonic() + delay)
        LOG.warning("UID %s: %s. Повтор через %s сек.", key[-1], reason, delay)


def run(poller, sleep=time.sleep):
    failures = 0
    last_heartbeat = None
    while True:
        try:
            poller.poll()
        except Exception as exc:
            # Reconnect on the next iteration instead of exiting after an IMAP,
            # network or unexpected processing error. Avoid logging sensitive URLs.
            delay = min(RETRY_INTERVAL * 2 ** min(failures, 4), MAX_RETRY_INTERVAL)
            failures += 1
            detail = str(exc) if isinstance(exc, MailboxError) else type(exc).__qualname__
            LOG.error("Ошибка цикла (%s), повтор через %s сек.", detail, delay)
        else:
            failures = 0
            delay = POLL_INTERVAL
            now = time.monotonic()
            if last_heartbeat is None or now - last_heartbeat >= 300:
                LOG.info("Проверка почты выполнена, бот продолжает работу")
                last_heartbeat = now
        sleep(delay)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = load_config()
    state_dir = Path(os.environ.get("RLISTS_STATE_DIR", "state"))
    state_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(state_dir / "deliveries.sqlite3")) as db:
        LOG.info("Бот запущен. Интервал проверки почты: %s сек.", POLL_INTERVAL)
        run(Poller(config, DeliveryStore(db)))


if __name__ == "__main__":
    main()
