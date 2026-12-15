"""The menu bar icon's AppKit side: the only module that imports PyObjC (the optional `menubar` extra).

menubar.py decides what the icon and menu say; this module only draws them and runs what is chosen. AppKit
objects are touched on the main thread only: the event stream, every request and every subprocess run on
worker threads and hand their results back with AppHelper.callAfter.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable

import objc
from AppKit import (NSAlert, NSAlertFirstButtonReturn, NSApplication, NSApplicationActivationPolicyAccessory,
                    NSAttributedString, NSColor, NSControlStateValueOff, NSControlStateValueOn, NSFont,
                    NSFontAttributeName, NSForegroundColorAttributeName, NSImage, NSImageLeft, NSMenu, NSMenuItem,
                    NSMutableAttributedString, NSStatusBar, NSVariableStatusItemLength, NSWorkspace)
from Foundation import NSURL, NSObject
from PyObjCTools import AppHelper

from . import machine, menubar

MARK = "gearshape.2"  # an SF Symbol, drawn as a template so it follows the menu bar's light or dark look


class Controller(NSObject):
    def init(self):
        self = objc.super(Controller, self).init()
        if self is None:
            return None
        self.client = None
        self.status = menubar.Status()
        self.actions = []
        self.menu_open = False
        self.pending = False
        self.item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
        button = self.item.button()
        image = NSImage.imageWithSystemSymbolName_accessibilityDescription_(MARK, None)
        self.has_image = image is not None
        if image is not None:
            image.setTemplate_(True)
            button.setImage_(image)
            button.setImagePosition_(NSImageLeft)
        self.menu = NSMenu.alloc().init()
        self.menu.setAutoenablesItems_(False)
        self.menu.setDelegate_(self)
        self.item.setMenu_(self.menu)
        return self

    @objc.python_method
    def show(self, status: menubar.Status) -> None:
        self.status = status
        self._draw_icon(menubar.icon(status))
        if self.menu_open:
            self.pending = True  # applied when the menu closes
        else:
            self._build(self.menu, menubar.menu(status), top=True)

    @objc.python_method
    def _draw_icon(self, icon: menubar.Icon) -> None:
        button = self.item.button()
        text = icon.text if self.has_image else " ".join(t for t in ("SF", icon.text) if t)
        font = {NSFontAttributeName: NSFont.menuBarFontOfSize_(0)}
        title = NSMutableAttributedString.alloc().initWithString_attributes_(f" {text}" if text else "", font)
        if icon.dot:
            color = NSColor.systemRedColor() if icon.dot == "red" else NSColor.systemOrangeColor()
            title.appendAttributedString_(NSAttributedString.alloc().initWithString_attributes_(
                " ●", {**font, NSForegroundColorAttributeName: color}))
        button.setAttributedTitle_(title)
        button.setAppearsDisabled_(icon.off)
        button.setAccessibilityLabel_(icon.label)

    @objc.python_method
    def _build(self, menu, items: list[menubar.Item], top: bool = False) -> None:
        if top:
            self.actions = []
        menu.removeAllItems()
        for item in items:
            if item is menubar.SEPARATOR:
                menu.addItem_(NSMenuItem.separatorItem())
                continue
            entry = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(item.title, None, "")
            if item.action is not None:
                entry.setTarget_(self)
                entry.setAction_("pick:")
                entry.setTag_(len(self.actions))
                self.actions.append(item.action)
            entry.setEnabled_(item.enabled)
            entry.setState_(NSControlStateValueOn if item.checked else NSControlStateValueOff)
            if item.submenu is not None:
                sub = NSMenu.alloc().init()
                sub.setAutoenablesItems_(False)
                self._build(sub, item.submenu)
                entry.setSubmenu_(sub)
            menu.addItem_(entry)

    def menuWillOpen_(self, menu):
        self.menu_open = True

    def menuDidClose_(self, menu):
        self.menu_open = False
        if self.pending:
            self.pending = False
            self._build(self.menu, menubar.menu(self.status), top=True)

    @objc.IBAction
    def pick_(self, sender):
        tag = sender.tag()
        if 0 <= tag < len(self.actions):
            self._do(self.actions[tag])

    @objc.python_method
    def _do(self, action: tuple) -> None:
        kind, *rest = action
        if kind == "open":
            NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(rest[0]))
        elif kind == "open_file":
            NSWorkspace.sharedWorkspace().openURL_(NSURL.fileURLWithPath_(rest[0]))
        elif kind == "merge":
            repo, job_id, pr, about = rest
            if self._confirm(f"Merge PR #{pr}?", about, "Merge"):
                self._work(lambda: self.client.merge(repo, job_id))
        elif kind == "auto":
            repo, on = rest
            self._work(lambda: self.client.set_auto(repo, on))
        elif kind == "stop":
            if self._confirm("Stop the factory server?", menubar.stop_prompt(rest[0]), "Stop"):
                self._work(menubar.stop_server)
        elif kind == "start":
            self._work(lambda: self.client.start())
        elif kind == "quit":
            NSApplication.sharedApplication().terminate_(None)  # the server keeps running

    @objc.python_method
    def _confirm(self, message: str, informative: str, button: str) -> bool:
        alert = NSAlert.alloc().init()
        alert.setMessageText_(message)
        alert.setInformativeText_(informative)
        alert.addButtonWithTitle_(button)
        alert.addButtonWithTitle_("Cancel")
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        return alert.runModal() == NSAlertFirstButtonReturn

    @objc.python_method
    def _work(self, task: Callable[[], str | None]) -> None:
        """Run an action off the main thread; an error comes back to show in an alert."""
        def run() -> None:
            error = task()
            if error:
                AppHelper.callAfter(self._alert, error)
        threading.Thread(target=run, daemon=True).start()

    @objc.python_method
    def _alert(self, error: str) -> None:
        alert = NSAlert.alloc().init()
        alert.setMessageText_("The factory couldn't do that")
        alert.setInformativeText_(error)
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        alert.runModal()


def run(fd: int) -> None:
    """Put the icon in the menu bar, say so in menubar.lock (held on `fd`) and run until quit."""
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)  # no Dock icon, no app menu
    controller = Controller.alloc().init()
    client = menubar.Client(lambda status: AppHelper.callAfter(controller.show, status))
    controller.client = client
    controller.show(client.status)
    machine.write_menubar(fd, {"pid": os.getpid()})
    threading.Thread(target=client.run, args=(threading.Event(),), daemon=True, name="menubar-events").start()
    AppHelper.runEventLoop()
