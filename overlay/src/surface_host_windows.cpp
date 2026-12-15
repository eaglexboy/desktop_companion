// Windows backend: no layer-shell protocol exists outside Wayland, so this
// is a plain always-on-top tool window instead of a compositor surface (see
// Main.qml/SpeechBubble.qml/PermissionPrompt.qml's `flags:` line for the
// Qt::Tool | Qt::WindowStaysOnTopHint that replaces the LayerOverlay layer).
// marginLeft/marginTop stay output-local exactly as on Linux (Main.qml
// computes them that way regardless of platform), so this backend adds them
// to the anchored screen's own top-left to get a window-manager-global
// position, and calls QWindow::setPosition() with that instead of setting
// layer-shell margins.
//
// No focus stealing (ADR_WINDOWS_PORT.md 2.3) is WS_EX_NOACTIVATE, toggled
// directly on the native HWND -- same mechanism proven live-togglable
// without recreating the window in the phase 1 overlay spike's
// click_through.cpp (WS_EX_TRANSPARENT; WS_EX_NOACTIVATE is just another
// extended-style bit).
#include "surface_host.h"

#include <QGuiApplication>
#include <QScreen>

#include <windows.h>

namespace
{
    void setExStyleBit(QQuickWindow *window, LONG_PTR bit, bool set)
    {
        if (!window || !window->handle())
            return;
        HWND hwnd = reinterpret_cast<HWND>(window->winId());
        LONG_PTR style = GetWindowLongPtr(hwnd, GWL_EXSTYLE);
        LONG_PTR wanted = set ? (style | bit) : (style & ~bit);
        if (wanted != style)
            SetWindowLongPtr(hwnd, GWL_EXSTYLE, wanted);
    }

    void setNoActivate(QQuickWindow *window, bool noActivate)
    {
        setExStyleBit(window, WS_EX_NOACTIVATE, noActivate);
    }
}

void SurfaceHost::apply()
{
    if (!m_window)
        return;
    if (!m_window->handle())
        m_window->create();
    QScreen *screen = m_window->screen();
    if (!screen)
        return;
    const QPoint global = screen->geometry().topLeft() + QPoint(qRound(m_marginLeft), qRound(m_marginTop));
    m_window->setPosition(global);
    applyKeyboardInteractive();
}

void SurfaceHost::applyKeyboardInteractive()
{
    setNoActivate(m_window, !m_keyboardInteractive);
    if (!m_keyboardInteractive || !m_window || !m_window->handle())
        return;
    // Clearing WS_EX_NOACTIVATE above only makes the window eligible to be
    // activated on some later click -- it does not itself move Win32
    // keyboard focus here, confirmed live (typing into the interaction bar
    // went nowhere, and the presence source -- which polls
    // GetForegroundWindow() -- kept reporting whatever app had focus
    // before the bar opened, right down to relocating the avatar to that
    // app's own monitor). This runs synchronously inside the global
    // hotkey's own handler (ShortcutManager -> Main.qml ->
    // root.interactive = true), which is one of the cases Windows exempts
    // from its foreground-lock restriction on background processes
    // stealing focus -- SetForegroundWindow is expected to actually
    // succeed here, unlike from an arbitrary later callback.
    HWND hwnd = reinterpret_cast<HWND>(m_window->winId());
    SetForegroundWindow(hwnd);
    SetFocus(hwnd);
}

void SurfaceHost::applyClickThrough()
{
    // WS_EX_TRANSPARENT: clicks pass through to whatever is beneath this
    // window, without touching what gets painted -- unlike
    // QWindow::setMask() (see surface_host.h's own comment on this
    // property for why that is the wrong tool here).
    setExStyleBit(m_window, WS_EX_TRANSPARENT, m_clickThrough);
}

bool SurfaceHost::moveToScreen(const QString &screenName)
{
    if (!m_window)
        return false;
    for (QScreen *screen : QGuiApplication::screens())
    {
        if (screen->name() != screenName)
            continue;
        if (!m_window->handle())
            m_window->create();
        m_window->setScreen(screen);
        return true;
    }
    return false;
}
