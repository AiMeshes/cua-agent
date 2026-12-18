"""Offline unit tests for the shared web tools & CodeAct helpers.

Run with:  python -m unittest discover -s tests -v
"""
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from window import web_tools as wt  # noqa: E402


class ReaderTests(unittest.TestCase):
    def test_extract_page_title_headings_links_iframes(self):
        html = (
            "<!doctype html><html><head><title>测试页面 - 示例</title>"
            '<meta name="description" content="这是描述">'
            "<style>.x{color:red}</style><script>var a=1;</script></head>"
            "<body><nav><a href='/home'>首页</a><a href='/about'>关于</a></nav>"
            "<main><h1>主标题</h1><h2>子标题</h2>"
            "<p>这是正文第一段，包含足够多的文字来测试抽取逻辑。</p>"
            "<p>第二段：<a href='https://example.org/doc'>文档链接</a> 和 "
            "<a href='javascript:void(0)'>无效链接</a>。</p>"
            "<table><tr><td>A</td><td>B</td></tr></table></main>"
            "<footer>页脚</footer><iframe src='/frame'></iframe></body></html>"
        )
        p = wt.extract_page(html, base_url="https://example.com/page", max_chars=2000)
        self.assertEqual(p["title"], "测试页面 - 示例")
        self.assertEqual(p["description"], "这是描述")
        self.assertEqual(p["headings"], ["主标题", "子标题"])
        self.assertIn({"text": "文档链接", "url": "https://example.org/doc"}, p["links"])
        self.assertNotIn("javascript:", " ".join(l["url"] for l in p["links"]))
        self.assertEqual(p["iframes"][0]["src"], "https://example.com/frame")
        self.assertIn("正文第一段", p["text"])
        self.assertNotIn("首页", p["text"])
        self.assertNotIn("页脚", p["text"])
        self.assertNotIn("var a=1", p["text"])

    def test_bing_parser(self):
        html = (
            '<ol><li class="b_algo"><h2><a href="https://www.bing.com/ck/a?!&&p=abc&u=a1'
            'aHR0cHM6Ly93d3cuZXhhbXBsZS5jb20vYQ&ntb=1">结果一标题</a></h2>'
            '<div class="b_caption"><p>这是摘要一</p></div></li>'
            '<li class="b_algo"><h2><a href="https://example.org/b">结果二</a></h2>'
            '<p class="b_lineclamp2">摘要二 <strong>重点</strong></p></li></ol>'
        )
        r = wt.parse_bing_results(html, limit=5)
        self.assertEqual(len(r), 2)
        self.assertEqual(r[0]["url"], "https://www.example.com/a")
        self.assertEqual(r[0]["title"], "结果一标题")
        self.assertIn("摘要一", r[0]["snippet"])
        self.assertEqual(r[1]["url"], "https://example.org/b")
        self.assertIn("摘要二", r[1]["snippet"])

    def test_ddg_parser(self):
        html = (
            '<div class="result results_links"><div class="result__body">'
            '<h2 class="result__title"><a class="result__a" '
            'href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.net%2Fp%3Fx%3D1&rut=abc">'
            'DDG 标题</a></h2>'
            '<a class="result__snippet" href="#">DDG 摘要文本</a></div></div>'
        )
        r = wt.parse_ddg_results(html, limit=5)
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["url"], "https://example.net/p?x=1")
        self.assertEqual(r[0]["title"], "DDG 标题")
        self.assertEqual(r[0]["snippet"], "DDG 摘要文本")


class SafetyTests(unittest.TestCase):
    def test_private_and_bad_schemes_rejected(self):
        for bad in [
            "http://127.0.0.1/",
            "http://localhost:8000/",
            "http://192.168.1.10/x",
            "http://10.0.0.5/x",
            "http://172.16.0.1/x",
            "http://169.254.169.254/latest/meta-data/",
            "file:///etc/passwd",
            "ftp://example.com/a",
        ]:
            with self.assertRaises(wt.URLSafetyError, msg=bad):
                wt.validate_public_url(bad)

    def test_challenge_detection(self):
        self.assertTrue(wt.detect_challenge("Just a moment...", "https://x.test", "Checking your browser"))
        self.assertTrue(wt.detect_challenge("安全验证", "https://x.test", "请完成验证"))
        self.assertTrue(wt.detect_challenge("", "https://x.test", "请输入验证码"))
        self.assertEqual(wt.detect_challenge("Example Domain", "https://example.com", "This domain is for use in examples."), "")


class EvidenceTests(unittest.TestCase):
    def test_add_dedupe_render_cite_save(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "evidence.json")
            ev = wt.EvidenceStore(path=path)
            ev.add("search", url="https://example.com/a", title="A", snippet="snippet A", query="q")
            ev.add("page", url="https://example.com/a", title="", snippet="longer snippet A")
            ev.add("page", url="https://example.org/b", title="B", snippet="snip B")
            self.assertEqual(len(ev.items), 2)
            self.assertEqual(ev.items[0]["id"], "E1")
            self.assertEqual(ev.items[0]["snippet"], "longer snippet A")
            self.assertEqual(ev.items[1]["id"], "E2")
            rendered = ev.render()
            self.assertIn("[E1]", rendered)
            self.assertIn("https://example.org/b", rendered)
            c = ev.cite("E1", "引用片段")
            self.assertTrue(c["ok"])
            self.assertTrue(c["citation"].startswith("[E1]"))
            self.assertIn("引用片段", ev.items[0]["snippet"])
            c2 = ev.cite("https://example.org/b")
            self.assertEqual(c2["id"], "E2")
            self.assertTrue(ev.save())
            
            with open(path, encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(len(saved), 2)


class ToolCallConversionTests(unittest.TestCase):
    def test_native_tool_calls_to_code(self):
        from window.agent import native_tool_calls_to_code, reasoning_content_of

        m1 = NS(tool_calls=[NS(function=NS(name="run_powershell", arguments='{"command": "Get-Date"}'))])
        code, names = native_tool_calls_to_code(m1)
        self.assertEqual(code, "run_powershell(command='Get-Date')")
        self.assertEqual(names, ["run_powershell"])

        m2 = NS(tool_calls=[
            NS(function=NS(name="write_file", arguments='{"path":"a.txt","content":"hi\\n"}')),
            NS(function=NS(name="finished", arguments='{"answer":"done"}')),
        ])
        code2, _ = native_tool_calls_to_code(m2)
        self.assertIn("write_file(path='a.txt', content='hi\\n')", code2)
        self.assertEqual(code2.splitlines()[-1], "finished(answer='done')")

        self.assertTrue(reasoning_content_of(NS(reasoning_content="think")) == "think")
        self.assertTrue(reasoning_content_of(NS(model_extra={"reasoning_content": "r"})) == "r")
        self.assertEqual(reasoning_content_of(NS(content="x")), "")


class LocalAgentHelperTests(unittest.TestCase):
    def test_local_agent_helpers(self):
        from webui.local_agent import native_tool_calls_to_code, reasoning_content_of

        m = NS(function_call=NS(name="finished", arguments='{"answer":"ok"}'))
        self.assertEqual(native_tool_calls_to_code(m)[0], "finished(answer='ok')")
        self.assertEqual(reasoning_content_of(NS(model_extra={"reasoning_content": "x"})), "x")


if __name__ == "__main__":
    unittest.main()
