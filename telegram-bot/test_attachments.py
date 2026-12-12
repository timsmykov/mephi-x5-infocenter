from io import BytesIO
import json
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw, ImageFont

from answer_models import AnswerModels
from attachments import Attachment, AttachmentError, MAX_BYTES
from interface import Interface
from question_backend import Answer
from telegram_api import ApiError, Telegram


def image(text="Недостача 600 рублей", fmt="JPEG"):
    page = Image.new("RGB", (1100, 240), "white")
    ImageDraw.Draw(page).text((40, 60), text, fill="black", font=ImageFont.truetype("DejaVuSans.ttf", 46))
    stream = BytesIO()
    page.save(stream, fmt)
    return stream.getvalue()


def pdf(*pages):
    images = [Image.open(BytesIO(image(text))) for text in pages]
    stream = BytesIO()
    images[0].save(stream, "PDF", save_all=True, append_images=images[1:])
    return stream.getvalue()


def text_pdf():
    # Build a small text-layer PDF without adding a PDF authoring dependency.
    body = b"BT /F1 14 Tf 50 700 Td (Where do I collect my order after pickup confirmation?) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(body), body),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    content = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(content))
        content += b"%d 0 obj\n%s\nendobj\n" % (i, obj)
    start = len(content)
    content += b"xref\n0 6\n0000000000 65535 f \n"
    content += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return content + b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % start


class FileTests(unittest.TestCase):
    def read(self, data, **options):
        api = Mock()
        api.download.return_value = data
        return Attachment("file", "").read(api, **options)

    def test_jpeg_png_webp(self):
        for fmt in ("JPEG", "PNG", "WEBP"):
            with self.subTest(fmt=fmt):
                result = self.read(image(fmt=fmt))
                self.assertIn("Недостача 600", result["text"])

    def test_pdf_text_and_scans(self):
        self.assertIn("pickup confirmation?", self.read(text_pdf())["text"])
        scans = self.read(pdf("Передача смены", "Недостача 600 рублей"))
        self.assertIn("[Стр. 1] Передача смены", scans["text"])
        self.assertIn("[Стр. 2] Недостача 600", scans["text"])
        self.assertEqual(self.read(pdf("Приёмка товара", ""))["skipped"], [2])

    def test_rejects_bad_files(self):
        for data in (b"not an image", b"%PDF-1.7\nbroken", pdf(*["text"] * 6)):
            with self.assertRaises(AttachmentError):
                self.read(data)

    def test_blank_photo_and_vision_reencoding(self):
        self.assertEqual(self.read(image(""))["text"], "")
        encoded = self.read(image(fmt="PNG"), vision=True)
        self.assertEqual(Image.open(BytesIO(encoded)).format, "JPEG")

    def test_file_download_is_bounded_even_if_telegram_omits_size(self):
        telegram = Telegram("fake")
        with patch.object(telegram, "call", return_value={"file_path": "photos/file_1.jpg"}), \
                patch("telegram_api.urlopen", return_value=BytesIO(b"12345")):
            with self.assertRaises(ApiError) as error:
                telegram.download("a", 4)
            self.assertEqual(error.exception.code, 413)
            self.assertNotIn("fake", str(error.exception))

    def test_vision_request_only_sends_normalized_image(self):
        model = AnswerModels("test")
        data = {"status": "completed", "output": [{"content": [
            {"type": "output_text", "text": json.dumps({"description": "Упаковка"})}]}]}
        with patch.object(model, "request", return_value=(data, {})) as request:
            self.assertEqual(model.describe_photo(b"jpeg"), "Упаковка")
            endpoint, payload = request.call_args.args
            self.assertEqual(endpoint, "responses")
            self.assertFalse(payload["store"])
            self.assertTrue(payload["input"][0]["content"][0]["image_url"].startswith("data:image/jpeg;base64,"))


class ChatTests(unittest.TestCase):
    def setUp(self):
        self.backend = Mock()
        self.backend.knowledge.registry.resolve.return_value = "staff"
        self.backend.answer.return_value = Answer("Проверьте кассу.", ("Инструкция",))
        self.api = Mock()
        self.api.download.return_value = image()
        self.api.call.return_value = {"message_id": 45}
        self.ui = Interface(self.backend)
        self.addCleanup(self.ui.preferences.close)
        self.msg = {"message_id": 10, "from": {"id": 42}, "chat": {"id": 42, "type": "private"}}
        self.photo = {"photo": [{"width": 10, "height": 20, "file_id": "preview"},
                                {"width": 1000, "height": 400, "file_id": "large"}]}

    def send(self, **fields):
        self.ui.handle(self.api, "bot", {"message": {**self.msg, **fields}})

    def test_photo_caption_and_idempotency(self):
        for _ in range(2):
            self.send(**self.photo, caption="Что делать при пересменке?")
        self.api.download.assert_called_once_with("large", MAX_BYTES)
        query = self.backend.answer.call_args.args[1]
        self.assertIn("пересменке?", query)
        self.assertIn("Недостача 600", query)
        self.assertIn("Инструкция", str(self.api.call.call_args))
        self.assertEqual(self.ui.preferences.execute("SELECT COUNT(*) FROM dialog_turns").fetchone()[0], 0)

    def test_question_in_pdf_runs_immediately(self):
        self.api.download.return_value = text_pdf()
        self.send(document={"mime_type": "application/pdf", "file_id": "text"})
        self.assertIn("pickup confirmation?", self.backend.answer.call_args.args[1])

    def test_no_caption_then_followup_and_no_ocr_in_ticket(self):
        self.send(document={"mime_type": "image/png", "file_id": "doc"})
        self.backend.answer.assert_not_called()
        self.backend.answer.return_value = Answer("Нет данных", kind="no_evidence")
        self.api.call.return_value = {"message_id": 51}
        self.send(text="Что делать?", message_id=50)
        self.assertIn("600", self.backend.answer.call_args.kwargs["context"].questions[0])
        ticket = self.ui.preferences.execute("SELECT questions FROM support_tickets").fetchone()[0]
        self.assertEqual(json.loads(ticket), ["Что делать?"])

    def test_ocr_only_never_calls_model(self):
        self.send(**self.photo, caption="/ocr")
        self.assertIn("600", self.api.call.call_args.args[1]["text"])
        self.backend.answer.assert_not_called()

    def test_vision_requires_matching_user_and_is_one_shot(self):
        self.api.download.return_value = image("")
        self.send(**self.photo, caption="Что делать?")
        self.backend.models.describe_photo.assert_not_called()
        self.backend.models.describe_photo.return_value = "Повреждённая упаковка"
        for user in (99, 42, 42):
            callback = {"id": "test", "from": {"id": user}, "message": {**self.msg, "message_id": 45},
                        "data": "vision:10"}
            self.ui.handle(self.api, "bot", {"callback_query": callback})
            if user == 99:
                self.backend.models.describe_photo.assert_not_called()
        self.backend.models.describe_photo.assert_called_once()
        self.assertIn("Повреждённая упаковка", self.backend.answer.call_args.args[1])

    def test_explicit_vision_prompts_before_calling_model(self):
        self.send(**self.photo, caption="/vision Что повреждено?")
        self.assertIn("Отправить фото в OpenAI", str(self.api.call.call_args))
        self.backend.models.describe_photo.assert_not_called()
        self.backend.answer.assert_not_called()
        self.assertEqual(self.ui.photos[42, 42, 10][1].caption, "Что повреждено?")

    def test_reply_to_photo_preview_keeps_recognized_text(self):
        self.send(**self.photo)
        self.api.call.return_value = {"message_id": 60}
        self.send(message_id=59, text="Что делать?", reply_to_message={"message_id": 45})
        self.assertIn("600", self.backend.answer.call_args.kwargs["context"].questions[0])

    def test_mixed_readability_stops_answer(self):
        self.api.download.return_value = pdf("Передача смены", "")
        self.send(document={"mime_type": "application/pdf", "file_id": "doc"}, caption="Что делать?")
        self.assertIn("PDF (2)", str(self.api.call.call_args))
        self.backend.answer.assert_not_called()

    def test_limit_privacy_group_and_failure(self):
        self.send(**self.photo, chat={"id": -4, "type": "group"})
        self.send(document={"file_size": MAX_BYTES + 1, "mime_type": "application/pdf", "file_id": "a"})
        self.send(**self.photo, caption="Вопрос test@example.org")
        self.send(text="в" * 5001)
        self.api.download.assert_not_called()
        self.api.download.side_effect = ApiError("getFile")
        self.send(**self.photo)
        self.assertIn("скачать", str(self.api.call.call_args))
        self.backend.answer.assert_not_called()

    def test_transient_context_expires(self):
        self.send(**self.photo, caption="Что делать?")
        self.assertIsNotNone(self.ui.dialog.context((42, 42), 45))
        with patch("dialog.monotonic", return_value=10**12):
            self.assertIsNone(self.ui.dialog.context((42, 42), 45))
