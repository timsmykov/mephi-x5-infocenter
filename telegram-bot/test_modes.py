from unittest import TestCase
from unittest.mock import Mock, patch
from tempfile import TemporaryDirectory
import sqlite3, hmac, time, json
from urllib.parse import urlencode

from interface import Interface
from knowledge_backend import ReaderRegistry
from docs_api import verified_update, lookup
from source_reference import Citation
from question_backend import Answer
import test_regressions
import test_attachments


class Modes(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = sqlite3.connect(tmp.name+'/r')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE telegram_assignments(telegram_user_id, role, revoked_at, expires_at)')
        self.db.execute("INSERT INTO telegram_assignments VALUES(42,'management',NULL,NULL),(43,'staff',NULL,NULL)")
        self.db.commit()
        self.k = Mock()
        self.r = self.k.registry = ReaderRegistry(tmp.name+'/r')
        self.addCleanup(self.r.modes.close)
        self.api = Mock()
        self.api.call.return_value = {"message_id": 45}
        self.ui = Interface(Mock(knowledge=self.k))
        self.addCleanup(self.ui.preferences.close)
        self.msg = {"chat":{"id":42,"type":"private"},"message_id":12,"from":{"id":42}}
        self.u = {"message":self.msg}

    def click(self, role, uid=42):
        self.ui.handle(self.api,"bot",{"callback_query":{"data":"simulate:"+role,"id":"x",
            "message":self.msg,"from":{"id":uid}}})

    def test_manager_menu_and_restore(self):
        self.ui.handle(self.api,"bot",{"message":{**self.msg,"text":"/start"}})
        self.assertIn("simulate:menu", str(self.api.call.call_args))
        self.ui.photos[42,42,1] = (300, "private")
        for role in ("buyer","staff","management"):
            self.click(role)
            self.assertEqual(self.r.resolve(self.u),role)
            self.assertFalse(self.ui.photos)
        self.assertEqual(self.r.assigned(self.u),"management")

    def test_forged_callback_and_revocation(self):
        for uid in (43,44):
            self.click("management",uid)
            self.assertIn("только менеджер",str(self.api.call.call_args))
        self.click("staff")
        self.db.execute("UPDATE telegram_assignments SET revoked_at=1")
        self.db.commit()
        self.click("management")
        self.assertEqual(self.r.resolve(self.u),"buyer")

    def test_document_access_after_switch(self):
        self.k.clients_by_source = {"s":{r:Mock() for r in ("buyer","management")}}
        args = dict(slug="doc",source="s")
        self.k.clients_by_source["s"]["management"].call.return_value = dict(slug="doc",source_id="s",type="note",compiled_truth="private")
        self.k.clients_by_source["s"]["buyer"].call.return_value = None
        self.assertEqual(lookup(self.k,self.u,args)["text"],"private")
        self.click("buyer")
        with self.assertRaises(LookupError):
            lookup(self.k,self.u,args)

    def test_web_app_and_tickets(self):
        ticket = self.ui.support.offer((42,42),123,"management",["private"])
        self.click("buyer")
        self.assertIn("недоступно", self.ui.support.submit((42,42),ticket,self.r.resolve(self.u)))
        self.ui.backend.answer.return_value=Answer("Ответ",(Citation("src","page",1,"Учебный"),))
        with patch("interface.DOCS_URL","https://example.org/docs"),patch("docs_api.DOCS_URL","https://example.org/docs"):
            self.ui.handle(self.api,"bot",{"message":{**self.msg,"text":"Как забрать заказ?"}})
        self.assertIn("docs?source=src&slug=page&chunk=1",str(self.api.call.call_args))
        self.assertNotIn("Учебный",str(self.api.call.call_args))

    def test_signature(self):
        def signed(age):
            data=dict(auth_date=str(int(time.time())-age),user=json.dumps({"id":42}),signature="test")
            secret=hmac.digest(b"WebAppData",b"token","sha256")
            data["hash"]=hmac.digest(secret,"\n".join(f"{k}={data[k]}" for k in sorted(data)).encode(),"sha256").hex()
            return urlencode(data)
        valid=signed(1)
        self.assertEqual(self.r.resolve(verified_update(valid,"token")),"management")
        for raw in [signed(1000),valid.replace("42","43"),valid+"&user=0",""]:
            with self.assertRaises(ValueError):
                verified_update(raw,"token")

    def test_cash_close_both_captions(self):
        for caption in ("При закрытии кассы в праздник обнаружилась недостача. Что делать и кого уведомить?",
                        "Закрываю смену в праздник. Что делать?"):
            chat=test_attachments.ChatTests()
            chat.setUp()
            self.addCleanup(chat.doCleanups)
            t=test_regressions.ReconciliationTests()
            t.setUp()
            chat.backend.answer.side_effect=t.backend.answer
            chat.send(**chat.photo,caption=caption)
            for term in ("видеозаписи","аудита","управляющего"):
                self.assertIn(term,str(chat.api.call.call_args))

    def test_local_anydoc(self):
        import ocr_worker
        with patch.object(ocr_worker,"run_tool",wraps=ocr_worker.run_tool) as tools:
            self.assertIn("pickup confirmation?",ocr_worker.read_pdf(test_attachments.text_pdf())["text"])
            self.assertTrue(any("ocr='reject'" in str(c.args[0]) for c in tools.call_args_list))
            self.assertFalse(any("pdftotext" in c.args[0] for c in tools.call_args_list))

    def test_scan_matrix(self):
        for fmt in ("JPEG","PNG","PDF"):
            for n in (30,50,60,500,600):
                with self.subTest(fmt=fmt, amount=n):
                    msg = f"Недостача {n} рублей"
                    data = test_attachments.pdf(msg) if fmt=="PDF" else test_attachments.image(msg,fmt)
                    self.assertIn(msg,test_attachments.FileTests().read(data)["text"])
