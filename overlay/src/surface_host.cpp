// Platform-neutral property plumbing. apply()/applyKeyboardInteractive() are
// implemented once per platform -- see surface_host_linux.cpp and
// surface_host_windows.cpp.
#include "surface_host.h"

SurfaceHost::SurfaceHost(QObject *parent) : QObject(parent) {}

void SurfaceHost::setWindow(QQuickWindow *window)
{
    if (m_window == window)
        return;
    m_window = window;
    emit windowChanged();
    apply();
}

void SurfaceHost::setMarginLeft(qreal value)
{
    if (m_marginLeft == value)
        return;
    m_marginLeft = value;
    emit marginLeftChanged();
    apply();
}

void SurfaceHost::setMarginTop(qreal value)
{
    if (m_marginTop == value)
        return;
    m_marginTop = value;
    emit marginTopChanged();
    apply();
}

void SurfaceHost::setKeyboardInteractive(bool value)
{
    if (m_keyboardInteractive == value)
        return;
    m_keyboardInteractive = value;
    emit keyboardInteractiveChanged();
    applyKeyboardInteractive();
}

void SurfaceHost::setClickThrough(bool value)
{
    if (m_clickThrough == value)
        return;
    m_clickThrough = value;
    emit clickThroughChanged();
    applyClickThrough();
}
