"""Run in a separate GTK process on the test-only display."""
import os
from pathlib import Path
import sys
import time

# Xvfb has no GPU. Keep WebKit's Skia workers off the host NVIDIA EGL
# driver, which can crash during teardown even after the assertions pass.
os.environ["WEBKIT_DISABLE_COMPOSITING_MODE"] = "1"
os.environ["WEBKIT_DISABLE_DMABUF_RENDERER"] = "1"
os.environ["WEBKIT_SKIA_ENABLE_CPU_RENDERING"] = "1"
os.environ["LIBGL_ALWAYS_SOFTWARE"] = "1"
mesa = Path("/usr/share/glvnd/egl_vendor.d/50_mesa.json")
if mesa.is_file():
    os.environ["__EGL_VENDOR_LIBRARY_FILENAMES"] = str(mesa)

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import GLib, Gtk, WebKit2


def evaluate(script):
    results = []

    def done(view, result, *_):
        try:
            results.append(view.evaluate_javascript_finish(result).to_string())
        except GLib.Error as exc:
            results.append(exc)

    browser.evaluate_javascript(script, -1, None, None, None, done, None)
    while not results:
        GLib.MainContext.default().iteration(True)
    if isinstance(results[0], Exception):
        raise results[0]
    return results[0]


def wait_for(expression):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if evaluate(f"Boolean({expression})") == "true":
            return
        time.sleep(0.05)
    raise AssertionError(expression)


window = Gtk.Window()
window.set_default_size(1200, 820)
browser = WebKit2.WebView.new_with_context(WebKit2.WebContext.new_ephemeral())
window.add(browser)
window.show_all()
browser.load_uri(sys.argv[1])
wait_for("document.querySelector('#list button') && !document.querySelector('#create').disabled")
wait_for("document.querySelector('.brand img').naturalWidth && document.querySelector('#art').naturalWidth")
assert evaluate("document.querySelector('link[rel=icon]').getAttribute('href')") == "/favicon.svg"
evaluate("""
window.el = id => document.getElementById(id);
window.typeText = text => {
    el('input').value = text;
    el('input').dispatchEvent(new Event('input'));
};
void 0;
""")
evaluate("el('rename').click(); el('name').value='First'; el('accept').click()")
wait_for("el('title').textContent === 'First' && !el('create').disabled")
evaluate("typeText('draft A'); el('create').click()")
wait_for("el('title').textContent !== 'First' && !el('create').disabled")
assert evaluate("el('input').value") == ""
evaluate("typeText('draft B'); [...el('list').children].find(x => x.textContent === 'First').click()")
wait_for("el('title').textContent === 'First' && !el('create').disabled")
assert evaluate("el('input').value") == "draft A"
# Type in the same event loop turn, before the HTTP acknowledgement can arrive.
evaluate("el('send').click(); typeText('следующее')")
wait_for("!el('create').disabled && el('turns').innerText.includes('reply')")
assert evaluate("el('input').value") == "следующее"
evaluate("el('send').click()")
wait_for("!el('create').disabled && el('turns').children.length === 2 && !el('new').disabled")
assert evaluate("el('input').value") == ""
evaluate("el('new').click(); el('accept').click()")
wait_for("el('turns').querySelector('.boundary') && !el('new').disabled")
# Delete the selected chat from a second tab while the first is polling.
first = browser
browser = WebKit2.WebView.new_with_context(first.get_context())
second_window = Gtk.Window()
second_window.set_default_size(1200, 820)
second_window.add(browser)
second_window.show_all()
browser.load_uri(sys.argv[1])
wait_for("document.querySelectorAll('#list button').length === 2")
evaluate("window.el = id => document.getElementById(id); void 0")
evaluate("[...el('list').children].find(x => x.textContent === 'First').click()")
wait_for("el('title').textContent === 'First' && !el('delete').disabled")
assert evaluate("el('turns').children.length") == "2"
evaluate("el('delete').click(); el('accept').click()")
wait_for("el('list').children.length === 1 && el('title').textContent !== 'First'")
browser = first
wait_for("el('list').children.length === 1 && el('title').textContent !== 'First'")
assert evaluate("el('status').textContent") == "Ready"
assert evaluate("el('input').value") == "draft B"
assert evaluate("el('turns').children.length") == "0"
