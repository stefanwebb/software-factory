"""The menu bar icon's AppKit side: the only module that imports PyObjC (the optional `menubar` extra).

menubar.py decides what the icon and menu say; this module only draws them and runs what is chosen. AppKit
objects are touched on the main thread only: the event stream, every request and every subprocess run on
worker threads and hand their results back with AppHelper.callAfter.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable

import objc
from AppKit import (NSAboutPanelOptionApplicationIcon, NSAboutPanelOptionApplicationName,
                    NSAboutPanelOptionApplicationVersion, NSAboutPanelOptionCredits, NSAboutPanelOptionVersion,
                    NSAlert, NSAlertFirstButtonReturn, NSApplication, NSApplicationActivationPolicyAccessory,
                    NSAttributedString, NSBezierPath, NSColor, NSCompositingOperationClear, NSControlStateValueOff,
                    NSControlStateValueOn, NSFont, NSFontAttributeName, NSForegroundColorAttributeName,
                    NSGraphicsContext, NSImage, NSImageLeft, NSLineCapStyleRound, NSLineJoinStyleRound,
                    NSLinkAttributeName, NSMenu, NSMenuItem, NSMutableAttributedString, NSMutableParagraphStyle,
                    NSParagraphStyleAttributeName, NSStatusBar, NSTextAlignmentCenter, NSVariableStatusItemLength,
                    NSWorkspace)
from Foundation import (NSURL, NSAffineTransform, NSDate, NSDateFormatter, NSDateFormatterMediumStyle,
                        NSDateFormatterShortStyle, NSLocale, NSMakeRect, NSObject, NSTimeZone)
from PyObjCTools import AppHelper

from . import machine, menubar, revision, selfupdate, updates

MARK_SIZE = 18  # points; the menu bar's usual icon height
ABOUT_MARK_SIZE = 64  # points; the About panel's icon


def _rounded(x: float, y: float, w: float, h: float, r: float):
    return NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(x, y, w, h), r, r)


def _draw_mark(size: float, color) -> bool:
    """The factory's conveyor mark, from the 32-unit drawing in docs/favicon.svg and static/index.html, without
    its tile: a belt with three rollers, a box being made (corners only), a box on the belt and a finished, ticked
    box, `size` points square. In the menu bar only the shape matters: the image is a template, so the menu bar
    colours it for its light or dark look."""
    NSGraphicsContext.saveGraphicsState()
    scale = NSAffineTransform.transform()
    scale.scaleBy_(size / 32)
    scale.concat()
    color.set()
    belt = _rounded(4, 18, 24, 7, 3.5)
    belt.setLineWidth_(2)
    belt.stroke()
    for cx in (8, 16, 24):
        NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(cx - 1.1, 21.5 - 1.1, 2.2, 2.2)).fill()
    corners = NSBezierPath.bezierPath()  # a 6-unit box from (4, 7.5), drawn as its four corners
    for (x0, y0), (cx, cy), (x1, y1) in (((4, 9.3), (4, 7.5), (5.8, 7.5)), ((8.2, 7.5), (10, 7.5), (10, 9.3)),
                                         ((10, 11.7), (10, 13.5), (8.2, 13.5)), ((5.8, 13.5), (4, 13.5), (4, 11.7))):
        corners.moveToPoint_((x0, y0))
        corners.appendBezierPathWithArcFromPoint_toPoint_radius_((cx, cy), (x1, y1), 1)
        corners.lineToPoint_((x1, y1))
    corners.setLineWidth_(1.7)
    corners.setLineCapStyle_(NSLineCapStyleRound)
    corners.stroke()
    made = _rounded(13, 7.5, 6, 6, 1)
    made.setLineWidth_(1.7)
    made.stroke()
    _rounded(21.2, 6.7, 7.6, 7.6, 1.8).fill()
    tick = NSBezierPath.bezierPath()  # cut out of the finished box, as the favicon draws it in the tile's colour
    tick.moveToPoint_((23.1, 10.6))
    tick.lineToPoint_((24.5, 12))
    tick.lineToPoint_((27, 9.1))
    tick.setLineWidth_(1.6)
    tick.setLineCapStyle_(NSLineCapStyleRound)
    tick.setLineJoinStyle_(NSLineJoinStyleRound)
    NSGraphicsContext.currentContext().setCompositingOperation_(NSCompositingOperationClear)
    tick.stroke()
    NSGraphicsContext.restoreGraphicsState()
    return True


def mark(size: float = MARK_SIZE, template: bool = True):
    """The factory's mark: a template image for the menu bar, or one drawn in the label colour (which follows the
    light or dark look) for the About panel."""
    color = NSColor.blackColor() if template else NSColor.labelColor()
    image = NSImage.imageWithSize_flipped_drawingHandler_((size, size), True, lambda rect: _draw_mark(size, color))
    image.setTemplate_(template)
    image.setAccessibilityDescription_("Software factory")
    return image


def _credits(about: menubar.About):
    """The About panel's credits: one centred line per row, then the link, in the label colour."""
    style = NSMutableParagraphStyle.alloc().init()
    style.setAlignment_(NSTextAlignmentCenter)
    plain = {NSFontAttributeName: NSFont.systemFontOfSize_(NSFont.smallSystemFontSize()),
             NSForegroundColorAttributeName: NSColor.labelColor(), NSParagraphStyleAttributeName: style}
    dates = NSDateFormatter.alloc().init()
    dates.setDateStyle_(NSDateFormatterMediumStyle)
    dates.setTimeStyle_(NSDateFormatterShortStyle)
    dates.setLocale_(NSLocale.currentLocale())
    dates.setTimeZone_(NSTimeZone.localTimeZone())
    text = NSMutableAttributedString.alloc().initWithString_attributes_("", plain)
    for row in about.rows:
        value = row.text if row.timestamp is None else dates.stringFromDate_(
            NSDate.dateWithTimeIntervalSince1970_(row.timestamp))
        text.appendAttributedString_(NSAttributedString.alloc().initWithString_attributes_(
            f"{row.label}: {value}\n", plain))
    text.appendAttributedString_(NSAttributedString.alloc().initWithString_attributes_(
        about.link, {**plain, NSLinkAttributeName: NSURL.URLWithString_(about.link)}))
    return text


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
        self.revision = revision.Revision()  # run() sets the running one
        self.date = None  # the icon's commit time, once a lookup found it
        self.looking = False  # a lookup of that date is running
        self.about_window = None  # the standard About panel, once shown
        self.item =NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
        button = self.item.button()
        button.setImage_(mark())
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
        text = icon.text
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
        elif kind == "start":
            self._work(lambda: self.client.start())
        elif kind == "check_updates":  # Update to… checks again too, before asking to install
            def check() -> None:
                AppHelper.callAfter(self._checked, self.client.check_now())
            threading.Thread(target=check, daemon=True, name="menubar-updates").start()
        elif kind == "about":
            self._about()
        elif kind == "quit":
            self._quit(rest[0])

    @objc.python_method
    def _quit(self, running: int | None) -> None:
        """Quit Factory: stop the connected server (asking first when jobs are running), then exit. A stop that
        failed leaves the icon up, saying why."""
        app = NSApplication.sharedApplication()
        if running is None:
            app.terminate_(None)
            return
        if running and not self._confirm("Quit the factory?", menubar.stop_prompt(running), "Quit"):
            return

        def stop() -> None:
            error = menubar.quit_factory(True)
            if error:
                AppHelper.callAfter(self._alert, error)
            else:
                AppHelper.callAfter(app.terminate_, None)
        threading.Thread(target=stop, daemon=True, name="menubar-quit").start()

    @objc.python_method
    def _checked(self, check: updates.Check) -> None:
        """A check from the menu has ended: say what it found, or ask before installing its update."""
        dialog, confirm = self.client.answer(check)
        if not confirm:
            self._inform(dialog)
        elif self._confirm(dialog.title, dialog.text, "Update"):
            def update() -> None:
                outcome = self.client.update()
                if outcome is None:
                    return
                if outcome.relaunched:  # the new icon is up and shows the dialog
                    AppHelper.callAfter(self._hand_over)
                else:
                    AppHelper.callAfter(self._inform, selfupdate.outcome_dialog(outcome, self.revision.commit))
            threading.Thread(target=update, daemon=True, name="menubar-update").start()

    @objc.python_method
    def _hand_over(self) -> None:
        """Exit at once now that a new icon holds the lock: not through Quit or terminate_, so nothing a quit does
        (the server included) runs, and menubar.lock is never written again."""
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)

    @objc.python_method
    def _about(self) -> None:
        """Show the About panel with what is known now; look the commit's date up off the main thread if needed."""
        rev = self.revision
        if rev.commit is not None and self.date is None and not self.looking:
            self.looking = True

            def look() -> None:
                AppHelper.callAfter(self._dated, revision.commit_time(rev))
            threading.Thread(target=look, daemon=True, name="menubar-about").start()
        self._show_about()

    @objc.python_method
    def _dated(self, date: int | None) -> None:
        """A lookup's answer. None isn't final: the next About looks again."""
        self.looking = False
        self.date = date
        if self.about_window is not None and self.about_window.isVisible():
            self._show_about()

    @objc.python_method
    def _show_about(self) -> None:
        about = menubar.about(self.revision.commit, self.status.server_commit, self.date, self.looking)
        app = NSApplication.sharedApplication()
        app.activateIgnoringOtherApps_(True)
        before = list(app.windows())
        app.orderFrontStandardAboutPanelWithOptions_(self._about_options(about))
        if self.about_window is None:  # the panel is made at the first show and reused after
            self.about_window = next((w for w in app.windows() if w not in before), None)

    @objc.python_method
    def _about_options(self, about: menubar.About) -> dict:
        return {NSAboutPanelOptionApplicationName: about.name,
                NSAboutPanelOptionApplicationVersion: about.version,
                NSAboutPanelOptionVersion: "",  # not the Python interpreter's bundle version
                NSAboutPanelOptionApplicationIcon: mark(ABOUT_MARK_SIZE, template=False),
                NSAboutPanelOptionCredits: _credits(about)}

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
    def _inform(self, dialog: updates.Dialog) -> None:
        alert = NSAlert.alloc().init()
        alert.setMessageText_(dialog.title)
        alert.setInformativeText_(dialog.text)
        alert.addButtonWithTitle_("OK")
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        alert.runModal()

    @objc.python_method
    def _alert(self, error: str) -> None:
        alert = NSAlert.alloc().init()
        alert.setMessageText_("The factory couldn't do that")
        alert.setInformativeText_(error)
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        alert.runModal()


def run(fd: int, notice: updates.Dialog | None = None) -> None:
    """Put the icon in the menu bar, say so in menubar.lock (held on `fd`), show `notice` (from the icon this one
    replaced after an update) and run until quit."""
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)  # no Dock icon, no app menu
    controller = Controller.alloc().init()
    controller.revision = revision.running()  # at start: a checkout that moves on later doesn't change it
    client = menubar.Client(lambda status: AppHelper.callAfter(controller.show, status),
                            own=controller.revision.commit, check=updates.check, kind=selfupdate.detect(),
                            checkout=controller.revision.checkout, lock_fd=fd)
    controller.client = client
    controller.show(client.status)
    machine.write_menubar(fd, {"pid": os.getpid()})
    if notice is not None:
        AppHelper.callAfter(controller._inform, notice)
    client.request_check()
    threading.Thread(target=client.run, args=(threading.Event(),), daemon=True, name="menubar-events").start()
    AppHelper.runEventLoop()
