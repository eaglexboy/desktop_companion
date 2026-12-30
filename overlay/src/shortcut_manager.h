// Registers global shortcuts. Two backends, chosen by CMakeLists.txt:
// shortcut_manager_linux.cpp uses KF6GlobalAccel's documented QAction-based
// C++ API (KGlobalAccel::setShortcut() + the globalShortcutActiveChanged
// signal), which talks to the org.kde.kglobalaccel D-Bus service under the
// hood -- avoiding hand-rolling raw QDBusInterface calls against
// org.kde.KGlobalAccel's doRegister/setShortcutKeys methods and guessing at
// their undocumented flag bit values. shortcut_manager_windows.cpp has no
// such service to call: it uses RegisterHotKey + WM_HOTKEY directly (see
// that file for why push-to-talk release needs a GetAsyncKeyState poll on
// top of that).
#pragma once

#include <QAction>
#include <QObject>
#include <QQmlEngine>
#include <QString>

class ShortcutManager : public QObject
{
    Q_OBJECT
    QML_ELEMENT
    QML_UNCREATABLE("Created by main.cpp")

public:
    explicit ShortcutManager(QObject *parent = nullptr);
    ~ShortcutManager() override;

    // keySequence e.g. "Meta+Alt+D" (welcome's config.shortcuts.toggle_interaction).
    Q_INVOKABLE void registerToggleInteraction(const QString &keySequence);
    // mode: "hold" (press -> pushToTalkPressed, release -> pushToTalkReleased)
    // or "toggle" (each press -> pushToTalkToggled); matches
    // config.shortcuts.push_to_talk_mode.
    Q_INVOKABLE void registerPushToTalk(const QString &keySequence, const QString &mode);

signals:
    void toggleInteractionTriggered();
    void pushToTalkPressed();
    void pushToTalkReleased();
    void pushToTalkToggled();

private:
#ifdef Q_OS_WIN
    class WindowsImpl;
    WindowsImpl *m_windowsImpl = nullptr;
#else
    QAction m_toggleInteractionAction;
    QAction m_pushToTalkAction;
#endif
    QString m_pushToTalkMode = QStringLiteral("hold");
};
