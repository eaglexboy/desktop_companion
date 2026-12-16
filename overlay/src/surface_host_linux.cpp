// Linux backend: a thin, literal translation of the LayerShellQt.Window
// attached properties Main.qml/SpeechBubble.qml/PermissionPrompt.qml used to
// set directly (layer, anchors, exclusion zone, margins, keyboard
// interactivity) plus layer_shell_screen_helper.cpp's moveToScreen(), now
// gone -- its one call (LayerShellQt::Window::get(window)->setScreen())
// lives here instead. Behaviour is unchanged from before this refactor; only
// where the calls are made moved, from QML's declarative bindings to this
// object's property setters (surface_host.cpp).
#include "surface_host.h"

#include <LayerShellQt/Window>
#include <QGuiApplication>
#include <QMargins>
#include <QScreen>

namespace
{
    // LayerShellQt::Window::get() needs a real platform window to attach to;
    // the properties below used to apply as soon as QML created one (via the
    // attached-property mechanism), so force that creation here too rather than
    // waiting for `visible: true` -- setting a property before the surface is
    // shown must not silently do nothing.
    LayerShellQt::Window *layerWindowFor(QQuickWindow *window)
    {
        if (!window)
            return nullptr;
        if (!window->handle())
            window->create();
        return LayerShellQt::Window::get(window);
    }
}

void SurfaceHost::apply()
{
    auto *layerWindow = layerWindowFor(m_window);
    if (!layerWindow)
        return;
    layerWindow->setLayer(LayerShellQt::Window::LayerOverlay);
    layerWindow->setAnchors(LayerShellQt::Window::Anchors(LayerShellQt::Window::AnchorTop) | LayerShellQt::Window::Anchors(LayerShellQt::Window::AnchorLeft));
    layerWindow->setExclusiveZone(-1);
    QMargins margins = layerWindow->margins();
    margins.setLeft(qRound(m_marginLeft));
    margins.setTop(qRound(m_marginTop));
    layerWindow->setMargins(margins);
    applyKeyboardInteractive();
}

void SurfaceHost::applyKeyboardInteractive()
{
    auto *layerWindow = layerWindowFor(m_window);
    if (!layerWindow)
        return;
    layerWindow->setKeyboardInteractivity(m_keyboardInteractive ? LayerShellQt::Window::KeyboardInteractivityOnDemand : LayerShellQt::Window::KeyboardInteractivityNone);
}

void SurfaceHost::applyClickThrough()
{
    // No-op here: see surface_host.h's own comment on this property.
    // WindowMaskHelper's mask already makes a Wayland surface's input
    // region click-through, correctly, without touching what gets
    // painted -- nothing on this platform should set this property.
}

bool SurfaceHost::moveToScreen(const QString &screenName)
{
    for (QScreen *screen : QGuiApplication::screens())
    {
        if (screen->name() != screenName)
            continue;
        auto *layerWindow = layerWindowFor(m_window);
        if (!layerWindow)
            return false;
        layerWindow->setScreen(screen);
        return true;
    }
    return false;
}
