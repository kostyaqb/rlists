import imaplib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock, patch

import fitz
import requests

import main


CONFIG = {
    "email": "test@example.com", "password": "app-password",
    "folder": "Salary folder", "bot_token": "secret-test-token", "chat_id": "123",
}


def make_pdf():
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 50), "Test document")
        return doc.tobytes()


PDF = make_pdf()


def make_email(subject="04.26", pdf=PDF):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg.set_content("Test")
    if pdf is not None:
        msg.add_attachment(pdf, maintype="application", subtype="pdf", filename="salary.pdf")
    return msg.as_bytes()


class FakeMail:
    def __init__(self, messages, uidvalidity=b"1"):
        self.messages = messages
        self.uidvalidity = uidvalidity
        self.seen = set()
        self.fetched = []
        self.fail_store = False

    def response(self, name):
        assert name == "UIDVALIDITY"
        return name, [self.uidvalidity]

    def uid(self, command, *args):
        if command == "SEARCH":
            assert args == (None, "UNSEEN")
            return "OK", [b" ".join(uid for uid in self.messages if uid not in self.seen)]
        if command == "FETCH":
            uid, query = args
            assert query == "(BODY.PEEK[])"
            self.fetched.append(uid)
            return "OK", [(b"BODY[]", self.messages[uid]), b")"]
        if command == "STORE":
            uid, mode, flags = args
            assert mode == "+FLAGS.SILENT" and flags == r"(\Seen)"
            if self.fail_store:
                raise imaplib.IMAP4.abort("Disconnected")
            self.seen.add(uid)
            return "OK", [None]
        raise AssertionError(command)


class PollerTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.store = main.DeliveryStore(self.db)
        self.poller = main.Poller(CONFIG, self.store)

    @patch("main.send_to_telegram")
    def test_multiple_emails_and_subsequent_poll(self, send):
        mail = FakeMail({b"1": make_email(), b"2": make_email("05.26")})
        self.poller.process_mailbox(mail)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(mail.seen, {b"1", b"2"})
        mail.messages[b"3"] = make_email("06.26")
        self.poller.process_mailbox(mail)
        self.assertEqual(send.call_count, 3)
        self.assertEqual(mail.seen, {b"1", b"2", b"3"})

    @patch("main.time.monotonic", return_value=100)
    @patch("main.send_to_telegram")
    def test_failed_delivery_stays_unread_and_is_retried(self, send, clock):
        send.side_effect = [main.DeliveryError("Timeout"), None]
        mail = FakeMail({b"1": make_email()})
        self.poller.process_mailbox(mail)
        self.assertEqual(mail.seen, set())
        self.assertFalse(self.store.contains((CONFIG["email"], CONFIG["folder"], "1", "1")))
        self.poller.process_mailbox(mail)
        self.assertEqual(send.call_count, 1)
        clock.return_value = 131
        self.poller.process_mailbox(mail)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(mail.seen, {b"1"})

    @patch("main.send_to_telegram", side_effect=[main.DeliveryError("Bad PDF"), None])
    def test_failed_email_does_not_block_other_emails(self, send):
        mail = FakeMail({b"1": make_email(), b"2": make_email("05.26")})
        self.poller.process_mailbox(mail)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(mail.seen, {b"2"})

    @patch("main.send_to_telegram")
    def test_non_pdf_email_stays_unread_and_is_not_fetched_repeatedly(self, send):
        mail = FakeMail({b"1": make_email(pdf=None), b"2": make_email()})
        self.poller.process_mailbox(mail)
        self.poller.process_mailbox(mail)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(mail.seen, {b"2"})
        self.assertEqual(mail.fetched, [b"1", b"2"])

    @patch("main.send_to_telegram")
    def test_store_failure_and_restart_do_not_resend_confirmed_delivery(self, send):
        mail = FakeMail({b"1": make_email()})
        mail.fail_store = True
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                first = main.Poller(CONFIG, main.DeliveryStore(db))
                with self.assertRaises(imaplib.IMAP4.abort):
                    first.process_mailbox(mail)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(mail.seen, set())
            with closing(sqlite3.connect(path)) as db:
                second = main.Poller(CONFIG, main.DeliveryStore(db))
                mail.fail_store = False
                second.process_mailbox(mail)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(mail.seen, {b"1"})

    @patch("main.send_to_telegram")
    def test_uidvalidity_change_does_not_suppress_new_email(self, send):
        self.poller.process_mailbox(FakeMail({b"1": make_email()}, b"1"))
        self.poller.process_mailbox(FakeMail({b"1": make_email("05.26")}, b"2"))
        self.assertEqual(send.call_count, 2)

    @patch("main.time.monotonic", return_value=100)
    @patch("main.send_to_telegram")
    def test_rate_limit_delays_remaining_deliveries(self, send, clock):
        send.side_effect = [main.DeliveryError("429", retry_after=90), None, None]
        mail = FakeMail({b"1": make_email(), b"2": make_email("05.26")})
        self.poller.process_mailbox(mail)
        self.assertEqual(send.call_count, 1)
        clock.return_value = 189
        self.poller.process_mailbox(mail)
        self.assertEqual(send.call_count, 1)
        clock.return_value = 191
        self.poller.process_mailbox(mail)
        self.assertEqual(send.call_count, 3)
        self.assertEqual(mail.seen, {b"1", b"2"})

    @patch("main.send_to_telegram")
    def test_unparseable_pdf_is_still_delivered(self, send):
        mail = FakeMail({b"1": make_email(pdf=b"Corrupt PDF")})
        self.poller.process_mailbox(mail)
        self.assertIsNone(send.call_args.args[2])
        self.assertEqual(mail.seen, {b"1"})


class ConnectionTests(unittest.TestCase):
    @patch("main.imaplib.IMAP4_SSL")
    def test_connection_has_timeout_and_logs_out_on_exception(self, constructor):
        mail = constructor.return_value
        mail.login.return_value = ("OK", [])
        mail.select.return_value = ("OK", [])
        with self.assertRaises(RuntimeError):
            with main.connect_mail(CONFIG):
                raise RuntimeError("Processing error")
        constructor.assert_called_once_with("imap.mail.ru", 993, timeout=main.IMAP_TIMEOUT)
        mail.select.assert_called_once_with('"Salary folder"')
        mail.logout.assert_called_once()
        mail.close.assert_not_called()

    @patch("main.imaplib.IMAP4_SSL")
    def test_select_failure_closes_connection(self, constructor):
        mail = constructor.return_value
        mail.login.return_value = ("OK", [])
        mail.select.return_value = ("NO", [])
        with self.assertRaises(imaplib.IMAP4.error):
            with main.connect_mail(CONFIG):
                self.fail("Cannot proceed with unselected folder")
        mail.logout.assert_called_once()

    @patch("main.imaplib.IMAP4_SSL")
    def test_login_failure_closes_connection(self, constructor):
        mail = constructor.return_value
        mail.login.side_effect = imaplib.IMAP4.error("Invalid login")
        with self.assertRaises(main.MailboxError):
            with main.connect_mail(CONFIG):
                self.fail("Cannot proceed without login")
        mail.logout.assert_called_once()

    def test_main_loop_recovers_and_continues(self):
        poller = Mock()
        poller.poll.side_effect = [OSError(), imaplib.IMAP4.abort(), None] + [None] * 100
        sleeps = []

        def fake_sleep(delay):
            sleeps.append(delay)
            if len(sleeps) == 103:
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            main.run(poller, sleep=fake_sleep)
        self.assertEqual(sleeps[:4], [30, 60, 10, 10])
        self.assertEqual(poller.poll.call_count, 103)


class TelegramTests(unittest.TestCase):
    @patch("main.requests.post")
    def test_document_and_escaped_caption_delivered_in_one_call(self, post):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"ok": True}
        main.send_to_telegram(CONFIG, "A < B & C", "100.00", "rlist.pdf", PDF)
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertTrue(args[0].endswith("/sendDocument"))
        self.assertEqual(kwargs["timeout"], main.TELEGRAM_TIMEOUT)
        self.assertIn("A &lt; B &amp; C", kwargs["data"]["caption"])
        self.assertIn("<tg-spoiler>", kwargs["data"]["caption"])
        self.assertEqual(kwargs["files"]["document"], ("rlist.pdf", PDF, "application/pdf"))

    @patch("main.requests.post")
    def test_api_error_is_not_treated_as_success(self, post):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"ok": False}
        with self.assertRaises(main.DeliveryError):
            main.send_to_telegram(CONFIG, "April", None, "rlist.pdf", PDF)

    @patch("main.requests.post")
    def test_timeout_error_does_not_expose_bot_token(self, post):
        post.side_effect = requests.Timeout(f"URL with {CONFIG['bot_token']}")
        with self.assertRaises(main.DeliveryError) as error:
            main.send_to_telegram(CONFIG, "April", None, "rlist.pdf", PDF)
        self.assertNotIn(CONFIG["bot_token"], str(error.exception))

    @patch("main.requests.post")
    def test_api_retry_after(self, post):
        post.return_value.status_code = 429
        post.return_value.json.return_value = {"ok": False, "parameters": {"retry_after": 91}}
        with self.assertRaises(main.DeliveryError) as error:
            main.send_to_telegram(CONFIG, "April", None, "rlist.pdf", PDF)
        self.assertEqual(error.exception.retry_after, 91)


if __name__ == "__main__":
    unittest.main()
