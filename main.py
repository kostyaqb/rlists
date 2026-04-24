import imaplib
import json
import email
import time
import os
import fitz  # PyMuPDF
import re
import requests
from email.header import decode_header

def load_config():
    with open('config.json', 'r', encoding='utf-8') as f:
        return json.load(f)

def connect_mail():
    config = load_config()
    email_addr = config['email']
    password = config['password']
    folder = config['folder']

    try:
        mail = imaplib.IMAP4_SSL('imap.mail.ru', 993)
        mail.login(email_addr, password)
        print("✅ Успешно подключились к почте")

        typ, data = mail.select(folder)
        if typ == 'OK':
            print(f"✅ Выбрана папка '{folder}'")
        else:
            print(f"❌ Не удалось выбрать папку '{folder}'")

        return mail
    except Exception as e:
        print(f"❌ Ошибка подключения: {e}")
        return None

def find_unread_email(mail):
    typ, data = mail.search(None, 'UNSEEN')
    mail_ids = data[0].split()

    if not mail_ids:
        print("⏳ Нет непрочитанных писем, ждём...")
        return None

    latest_email_id = mail_ids[-1]
    typ, msg_data = mail.fetch(latest_email_id, '(RFC822)')
    raw_email = msg_data[0][1]
    msg = email.message_from_bytes(raw_email)

    print("✅ Непрочитанное письмо найдено!")
    print(f"From: {msg['From']}")
    print(f"Subject: {msg['Subject']}")

    return msg

def extract_pdf_from_msg(msg, readable_subject, original_subject):
    for part in msg.walk():
        if part.get_content_maintype() == 'multipart':
            continue
        if part.get_content_subtype() != 'pdf':
            continue

        filename = part.get_filename()
        if filename:
            match = re.search(r'(0[1-9]|1[0-2])\D(\d{2,4})', original_subject)
            if match:
                month_num = match.group(1)
                year = match.group(2)
                if len(year) == 2:
                    year = f"20{year}"
                date_suffix = f"{month_num}.{year}"
            else:
                date_suffix = "unknown"

            new_filename = f"rlist_{date_suffix}.pdf"
            filepath = os.path.join(os.getcwd(), new_filename)
            with open(filepath, 'wb') as f:
                f.write(part.get_payload(decode=True))
            print(f"✅ PDF сохранён: {filepath}")
            return filepath

    print("❌ PDF в письме не найден")
    return None

def extract_sum_from_line(words_sorted):
    candidate_words = [text for _, text in words_sorted[-3:]]
    combined = ''.join(candidate_words)
    cleaned = re.sub(r'[^\d\.\-]', '', combined)
    cleaned = cleaned.strip('.')

    if not cleaned:
        return None

    if cleaned.count('.') > 1:
        parts = cleaned.split('.')
        cleaned = parts[0] + '.' + ''.join(parts[1:])

    if re.fullmatch(r'-?\d+\.?\d*', cleaned):
        return cleaned
    return None

def decode_mime_str(s):
    decoded_fragments = decode_header(s)
    decoded_str = ""
    for fragment, encoding in decoded_fragments:
        if isinstance(fragment, bytes):
            if encoding:
                decoded_str += fragment.decode(encoding)
            else:
                decoded_str += fragment.decode('utf-8', errors='ignore')
        else:
            decoded_str += fragment
    return decoded_str

def convert_month_to_text(subject):
    months = {
        '01': 'Январь', '02': 'Февраль', '03': 'Март', '04': 'Апрель',
        '05': 'Май', '06': 'Июнь', '07': 'Июль', '08': 'Август',
        '09': 'Сентябрь', '10': 'Октябрь', '11': 'Ноябрь', '12': 'Декабрь'
    }

    match = re.search(r'(0[1-9]|1[0-2])\D(\d{2,4})', subject)
    if match:
        month_num = match.group(1)
        year = match.group(2)
        month_name = months.get(month_num)
        if month_name:
            if len(year) == 2:
                year = f"20{year}"
            return f"{month_name} {year}"
    return subject

def send_to_telegram(config, readable_subject, to_pay, pdf_path):
    bot_token = config['bot_token']
    chat_id = config['chat_id']

    text_message = f"""
📊 Расчетный лист за <b>{readable_subject}</b>
<tg-spoiler>    К ВЫПЛАТЕ:              {to_pay or '—'}</tg-spoiler>
"""
    text_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    text_payload = {
        'chat_id': chat_id,
        'text': text_message,
        'parse_mode': 'HTML'
    }
    try:
        response = requests.post(text_url, data=text_payload)
        if response.status_code == 200:
            print("✅ Текстовое сообщение отправлено в Telegram")
        else:
            print(f"❌ Ошибка отправки текста в Telegram: {response.text}")
            return
    except Exception as e:
        print(f"❌ Ошибка при отправке текста: {e}")
        return

    pdf_url = f"https://api.telegram.org/bot{bot_token}/sendDocument"
    try:
        with open(pdf_path, 'rb') as f:
            files = {'document': f}
            pdf_payload = {
                'chat_id': chat_id
            }
            response = requests.post(pdf_url, data=pdf_payload, files=files)
    except Exception as e:
        print(f"❌ Ошибка при открытии/отправке PDF: {e}")
        return

    if response.status_code == 200:
        print("✅ PDF отправлен в Telegram")
        time.sleep(1)
        try:
            os.remove(pdf_path)
            print(f"🗑️ PDF файл удалён: {pdf_path}")
        except Exception as e:
            print(f"❌ Ошибка при удалении файла: {e}")
    else:
        print(f"❌ Ошибка отправки PDF в Telegram: {response.text}")

def main():
    config = load_config()
    while True:
        mail = connect_mail()
        if not mail:
            print("❌ Не удалось подключиться к почте, ждём 30 секунд...")
            time.sleep(30)
            continue

        msg = find_unread_email(mail)
        if msg:
            original_subject = decode_mime_str(msg['Subject'])
            readable_subject = convert_month_to_text(original_subject)
            pdf_path = extract_pdf_from_msg(msg, readable_subject, original_subject)
            if pdf_path:
                doc = fitz.open(pdf_path)
                to_pay = None

                for page_num in range(doc.page_count):
                    page = doc.load_page(page_num)
                    words = page.get_text("words")

                    lines = {}
                    for w in words:
                        x0, y0, x1, y1, text = w[0], w[1], w[2], w[3], w[4]
                        y_key = round(y0, -1)
                        if y_key not in lines:
                            lines[y_key] = []
                        lines[y_key].append((x0, text))

                    for y in sorted(lines.keys()):
                        words_sorted = sorted(lines[y], key=lambda w: w[0])
                        texts = [t.strip() for _, t in words_sorted]
                        line_str = ' '.join(texts)

                        if 'РАБОТНИКУ:' in line_str:
                            to_pay = extract_sum_from_line(words_sorted)

                doc.close()

                print("\n" + "="*80)
                print("🔍 ИЗВЛЕЧЁННОЕ:")
                print("="*80)
                print(f"К ВЫПЛАТЕ РАБОТНИКУ:      {to_pay}")

                send_to_telegram(config, readable_subject, to_pay, pdf_path)

            else:
                print("❌ PDF не найден, задача завершена без отправки.")

            mail.close()
            mail.logout()
            print("✅ Задача завершена, контейнер останавливается.")
            break  # <<< ВАЖНО: выходим из цикла, чтобы завершить программу
        else:
            mail.close()
            mail.logout()
            print("⏳ Нет непрочитанных писем, проверим снова через 10 секунд...")
            time.sleep(10)

if __name__ == "__main__":
    main()
