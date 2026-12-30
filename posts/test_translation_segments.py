"""Translations replace prose only, with the original renderer owning layout."""

from django.test import SimpleTestCase

from .html_import import render_public_project_html
from .translation_segments import HtmlText
from .utils import render_markdown_with_toc


class TranslationSegmentTests(SimpleTestCase):
    def test_markdown_keeps_toc_anchors_code_tables_math_and_link_targets(self):
        html, toc = render_markdown_with_toc(
            '# 研究与验证\n\n这是一段 **强调** 内容，包含 $a < b$ 以及 '
            '[链接](https://example.org/a?x=1&y=2 "查看页面")。\n\n'
            '![示例](assets/one.png "标注")\n\n'
            '~~~python\nvalue = "保留内容"\n~~~\n\n'
            '| 按钮 | 次数 |\n|---|---|\n| 提交 | 2 |'
        )
        doc = HtmlText(html)
        self.assertEqual(doc.render(doc.texts), html)
        self.assertEqual(doc.texts, [
            "研究与验证", "这是一段", "强调", "内容，包含", "以及", "查看页面",
            "链接", "示例", "标注", "按钮", "次数", "提交",
        ])
        translated = doc.render([
            "Research", "An", "important", "example with", "and a", "View page",
            "link", "Example", "Label", "Button", "Count", "Submit",
        ])
        self.assertIn(f'<h1 id="{toc[0]["anchor"]}">Research</h1>', translated)
        self.assertIn('An <strong>important</strong> example with $a &lt; b$ and a', translated)
        self.assertIn('<a href="https://example.org/a?x=1&amp;y=2" title="View page">link</a>', translated)
        self.assertIn('<img alt="Example" src="assets/one.png" title="Label">', translated)
        self.assertIn('<td>Submit</td>', translated)
        self.assertIn(html[html.index("<pre>"):html.index("</pre>")], translated)

    def test_html_zip_grid_videos_and_captions_are_not_reserialized(self):
        html = render_public_project_html(
            '<section class="project-html-section"><h2>研究</h2>\n'
            '<div class="project-html-grid"><figure><img alt="视图" '
            'src="/media/projects/test.png" width="640"><figcaption>结果</figcaption></figure>\n'
            '<div><p>说明</p><video src="/media/projects/test.mp4"></video>'
            '<a href="https://example.org" title="到达">地址</a></div></div></section>'
        )
        doc = HtmlText(html)
        self.assertEqual(doc.texts, ["研究", "视图", "结果", "说明", "到达", "地址"])
        translations = ["Study", "View", "Results", "Details", "Go", "Address"]
        expected = html
        for original, replacement in zip(doc.texts, translations):
            expected = expected.replace(original, replacement)
        self.assertEqual(doc.render(translations), expected)

    def test_formulas_entities_urls_and_spacing_survive_adjacent_changes(self):
        html = (
            '<p>  A &amp; B&nbsp;&#36;x &lt; y&#36;  C\n'
            '参考 https://example.com/a?b=3&amp;c=4 与 assets/demo.png\r\n'
            r'公式 \(a_b\) 中间 \[x\] $$\begin{aligned}'
            '\ny = x + 1\n' + r'\end{aligned}$$ 结论'
            '<span class="katex"><span>原公式</span></span></p>'
            '<a href="mailto:a@example.org">a@example.org</a>'
            '<p><code>code()</code><br>128.5%</p>'
        )
        doc = HtmlText(html)
        self.assertEqual(doc.texts, ["A & B", "C", "参考", "与", "公式", "中间", "结论"])
        self.assertEqual(doc.render(doc.texts), html)
        changed = doc.render(["A < B", "D", "See", "and", "Math", "then", "Done"])
        expected = html.replace("A &amp; B", "A &lt; B").replace("  C\n", "  D\n")
        expected = expected.replace("参考", "See").replace("与", "and").replace("公式 ", "Math ")
        self.assertEqual(changed, expected.replace("中间", "then").replace("结论", "Done"))

    def test_document_without_translatable_text_needs_no_slots(self):
        html = (
            '<p>example.org/help</p><a href="https://example.org">example.org</a>'
            '<img src="assets/test.png" alt="test.png"><p>../images/pic.jpg</p>'
            r'<p>$\text{USD \$ and tax}$</p><pre>print("Hello")</pre>'
        )
        doc = HtmlText(html)
        self.assertEqual(doc.texts, [])
        self.assertEqual(doc.render([]), html)

    def test_inline_words_get_spaces_without_splitting_identifiers_or_touching_code(self):
        html = (
            '<p>这是<strong>重要</strong>的说明</p>'
            '<p>打开<a title="来源" href="https://example.org">Need<strong>Lens</strong></a>'
            '并执行<code>run()</code>命令</p>'
        )
        doc = HtmlText(html)
        self.assertEqual(doc.render(doc.texts), html)
        self.assertEqual(doc.render([
            "This is", "important", "information", "Open", "Source", "Need", "Lens", "and run", "now",
        ]), (
            '<p>This is <strong>important</strong> information</p>'
            '<p>Open <a title="Source" href="https://example.org">Need<strong>Lens</strong></a>'
            ' and run <code>run()</code> now</p>'
        ))

    def test_markup_cannot_be_added_through_attributes_or_text(self):
        html = '<img src="image.png" alt=\'a &amp; b\' title="中文"><p>正文</p>'
        doc = HtmlText(html)
        self.assertEqual(doc.render(['x\' onload="run"', 'a & b', 'x < 2']), (
            '<img src="image.png" alt=\'x&#x27; onload=&quot;run&quot;\' '
            'title="a &amp; b"><p>x &lt; 2</p>'
        ))
        for bad in ("", " ", None, "<img src=x>", "$x$", r"\(x\)", "new\nline", "\x00"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                doc.render(["A", "B", bad])
        for bad in (["A"], ["A", "B", "C", "D"], "abc", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                doc.render(bad)
