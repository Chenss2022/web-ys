"""检查 app.js 里用到的所有 DOM id 是否都在 index.html 中定义。
纯静态检查，用来提前抓拼写错误（没有浏览器也能跑）。
"""
import re
import sys
import os

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

d = os.path.dirname(os.path.abspath(__file__))
html = open(os.path.join(d, "index.html"), encoding="utf-8").read()
js = open(os.path.join(d, "app.js"), encoding="utf-8").read()

html_ids = set(re.findall(r'id="([^"]+)"', html))
js_ids = set(re.findall(r"""\$\(\s*['"]([^'"]+)['"]\s*\)""", js))

# 动态创建的元素不需要在 html 里
missing = sorted(js_ids - html_ids)
unused = sorted(html_ids - js_ids)

print("index.html 中定义的 id:", len(html_ids))
print("app.js 中引用的 id :", len(js_ids))
print()
if missing:
    print("[X] app.js 引用了但 HTML 里没有的 id：")
    for m in missing:
        print("    -", m)
else:
    print("[OK] app.js 引用的 id 全部存在")

if unused:
    print()
    print("[i] HTML 里定义但 app.js 没直接引用的 id（可能由 CSS 或事件委托使用）：")
    for u in unused:
        print("    -", u)

# 检查 CSS 类名是否大致对得上
css = open(os.path.join(d, "style.css"), encoding="utf-8").read()
css_classes = set(re.findall(r"\.([a-zA-Z][\w-]*)", css))
js_classes = set()
for m in re.findall(r"""el\(\s*['"][^'"]*['"]\s*,\s*['"]([^'"]+)['"]""", js):
    for c in m.split():
        js_classes.add(c)
for m in re.findall(r"""classList\.(?:add|toggle)\(\s*['"]([^'"]+)['"]""", js):
    js_classes.add(m)

no_style = sorted(js_classes - css_classes)
print()
if no_style:
    print("[!] JS 里用了但 CSS 没定义的 class（不影响功能，只是没样式）：")
    for c in no_style:
        print("    -", c)
else:
    print("[OK] JS 用到的 class 都有对应样式")

sys.exit(1 if missing else 0)
