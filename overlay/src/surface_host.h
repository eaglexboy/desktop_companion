// Stands in for Main.qml/SpeechBubble.qml/PermissionPrompt.qml's direct use
// of org.kde.layershell's attached Window properties (LayerShellQt.Window.*).
// QML cannot import a module conditionally -- an import that fails to
// resolve aborts loading the whole file, even on a platform that would never
// execute that branch -- so this one C++ type stands in for it everywhere,
// with two backends chosen by CMakeLists.txt (surface_host_linux.cpp,
// LayerShellQt-backed; surface_host_windows.cpp, plain always-on-top window
// + WS_EX_NOACTIVATE). Every surface in this app wants the same shape: an
// always-on-top overlay layer, top-left anchored, no exclusion zone,
// output-local margins -- so that shape is hard-coded here rather than
// exposed as knobs QML never actually varies.
#pragma once

#include <QObject>
#include <QQmlEngine>
#include <QQuickWindow>
#include <QString>

class SurfaceHost : public QObject
{
    Q_OBJECT
    QML_ELEMENT
    Q_PROPERTY(QQuickWindow *window READ window WRITE setWindow NOTIFY windowChanged)
    // Output-local position, same semantics LayerShellQt.Window.margins.left/top
    // had: an offset from the top-left of whichever output this surface is
    // currently anchored to (see moveToScreen()).
    Q_PROPERTY(qreal marginLeft READ marginLeft WRITE setMarginLeft NOTIFY marginLeftChanged)
    Q_PROPERTY(qreal marginTop READ marginTop WRITE setMarginTop NOTIFY marginTopChanged)
    // Only Main.qml's input bar ever sets this true. false means "never take
    // keyboard focus," so the surface never steals focus from whatever
    // application the user was last in -- Linux's KeyboardInteractivityNone,
    // Windows' WS_EX_NOACTIVATE.
    Q_PROPERTY(bool keyboardInteractive READ keyboardInteractive WRITE setKeyboardInteractive NOTIFY keyboardInteractiveChanged)
    // Windows only (see surface_host_windows.cpp): makes the whole window
    // pass every click through to whatever is beneath it, without clipping
    // what gets painted. SpeechBubble.qml used WindowMaskHelper's 1x1
    // input-only mask for this -- correct on Linux, where a layer-shell
    // surface's input region is a separate Wayland protocol concept from
    // its painted content, but confirmed live to ALSO clip Windows'
    // painted content to that same 1x1 rect (QWindow::setMask() there is
    // SetWindowRgn, which Win32 defines as governing both), so the whole
    // bubble silently rendered as one invisible pixel. No-op on Linux
    // (surface_host_linux.cpp): WindowMaskHelper's mask already does the
    // right thing there, so nothing there should call this.
    Q_PROPERTY(bool clickThrough READ clickThrough WRITE setClickThrough NOTIFY clickThroughChanged)

public:
    explicit SurfaceHost(QObject *parent = nullptr);

    QQuickWindow *window() const { return m_window; }
    void setWindow(QQuickWindow *window);

    qreal marginLeft() const { return m_marginLeft; }
    void setMarginLeft(qreal value);

    qreal marginTop() const { return m_marginTop; }
    void setMarginTop(qreal value);

    bool keyboardInteractive() const { return m_keyboardInteractive; }
    void setKeyboardInteractive(bool value);

    bool clickThrough() const { return m_clickThrough; }
    void setClickThrough(bool value);

    // Re-homes the surface to the named output. Call before giving
    // marginLeft/marginTop their new output-local values. Returns false (and
    // changes nothing) if no output has that name.
    Q_INVOKABLE bool moveToScreen(const QString &screenName);

signals:
    void windowChanged();
    void marginLeftChanged();
    void marginTopChanged();
    void keyboardInteractiveChanged();
    void clickThroughChanged();

private:
    // One definition of each in surface_host_linux.cpp, the other in
    // surface_host_windows.cpp -- never both in the same build.
    void apply();
    void applyKeyboardInteractive();
    void applyClickThrough();

    QQuickWindow *m_window = nullptr;
    qreal m_marginLeft = 0;
    qreal m_marginTop = 0;
    bool m_keyboardInteractive = false;
    bool m_clickThrough = false;
};
