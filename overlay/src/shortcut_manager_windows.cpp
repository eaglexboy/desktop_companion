// Windows global shortcuts: there is no equivalent to KGlobalAccel /
// org.kde.kglobalaccel outside KDE, so this registers plain thread-wide
// hotkeys with RegisterHotKey (HWND = nullptr posts WM_HOTKEY to this
// thread's message queue rather than a specific window) and catches them
// with a QAbstractNativeEventFilter.
//
// RegisterHotKey (with MOD_NOREPEAT) fires exactly once per physical key
// press and never on release -- there is no WM_HOTKEY-up. Toggle-interaction
// only needs the press. Push-to-talk's "hold" mode needs the release too
// (ADR_WINDOWS_PORT.md 2.3: "for hold-to-talk, poll GetAsyncKeyState until
// release"), so once a push-to-talk press fires, a short timer polls
// GetAsyncKeyState on the same base key until it's no longer down.
#include "shortcut_manager.h"

#include <QAbstractNativeEventFilter>
#include <QByteArray>
#include <QCoreApplication>
#include <QDebug>
#include <QKeyCombination>
#include <QKeySequence>
#include <QTimer>

#include <windows.h>

namespace
{
    constexpr int kToggleInteractionId = 1;
    constexpr int kPushToTalkId = 2;

    // Qt::Key_A..Z and Key_0..9 share ASCII's codes, which are also VK_A..Z/0..9
    // on Windows -- true by design on both sides, not a coincidence worth
    // guarding against. Named keys have no such shortcut and need a lookup.
    quint32 vkFromQtKey(int key)
    {
        if (key >= Qt::Key_A && key <= Qt::Key_Z)
            return static_cast<quint32>('A' + (key - Qt::Key_A));
        if (key >= Qt::Key_0 && key <= Qt::Key_9)
            return static_cast<quint32>('0' + (key - Qt::Key_0));
        if (key >= Qt::Key_F1 && key <= Qt::Key_F24)
            return VK_F1 + static_cast<quint32>(key - Qt::Key_F1);
        switch (key)
        {
        case Qt::Key_Escape:
            return VK_ESCAPE;
        case Qt::Key_Tab:
            return VK_TAB;
        case Qt::Key_Space:
            return VK_SPACE;
        case Qt::Key_Return:
        case Qt::Key_Enter:
            return VK_RETURN;
        case Qt::Key_Backspace:
            return VK_BACK;
        case Qt::Key_Delete:
            return VK_DELETE;
        case Qt::Key_Insert:
            return VK_INSERT;
        case Qt::Key_Home:
            return VK_HOME;
        case Qt::Key_End:
            return VK_END;
        case Qt::Key_PageUp:
            return VK_PRIOR;
        case Qt::Key_PageDown:
            return VK_NEXT;
        case Qt::Key_Left:
            return VK_LEFT;
        case Qt::Key_Right:
            return VK_RIGHT;
        case Qt::Key_Up:
            return VK_UP;
        case Qt::Key_Down:
            return VK_DOWN;
        default:
            return 0;
        }
    }

    UINT modsFromQt(Qt::KeyboardModifiers mods)
    {
        // MOD_NOREPEAT: one WM_HOTKEY per physical press, not a stream while held.
        UINT result = MOD_NOREPEAT;
        if (mods & Qt::ControlModifier)
            result |= MOD_CONTROL;
        if (mods & Qt::AltModifier)
            result |= MOD_ALT;
        if (mods & Qt::ShiftModifier)
            result |= MOD_SHIFT;
        if (mods & Qt::MetaModifier)
            result |= MOD_WIN;
        return result;
    }

    // Parses e.g. "Ctrl+Alt+D" via Qt's own QKeySequence, then maps it to Win32
    // MOD_*/VK_* codes. False if empty, a chord of more than one key
    // (RegisterHotKey has no concept of that), or a key with no VK mapping above.
    bool parseHotkey(const QString &keySequence, UINT *mods, UINT *vk)
    {
        const QKeySequence seq(keySequence);
        if (seq.count() != 1)
            return false;
        const QKeyCombination combo = seq[0];
        const quint32 code = vkFromQtKey(combo.key());
        if (code == 0)
            return false;
        *mods = modsFromQt(combo.keyboardModifiers());
        *vk = code;
        return true;
    }
}

// Owns the thread-wide WM_HOTKEY registrations and the one native event
// filter that catches them. Kept separate from ShortcutManager itself so
// that type's header (and main.cpp, which only constructs a ShortcutManager)
// stay identical across both backends.
class ShortcutManager::WindowsImpl : public QAbstractNativeEventFilter
{
public:
    explicit WindowsImpl(ShortcutManager *owner) : m_owner(owner)
    {
        QCoreApplication::instance()->installNativeEventFilter(this);
        m_releasePoll.setInterval(30);
        QObject::connect(&m_releasePoll, &QTimer::timeout, m_owner, [this]
                         { pollRelease(); });
    }

    ~WindowsImpl() override
    {
        QCoreApplication::instance()->removeNativeEventFilter(this);
        UnregisterHotKey(nullptr, kToggleInteractionId);
        UnregisterHotKey(nullptr, kPushToTalkId);
    }

    void registerToggleInteraction(const QString &keySequence)
    {
        UnregisterHotKey(nullptr, kToggleInteractionId);
        UINT mods = 0, vk = 0;
        if (!parseHotkey(keySequence, &mods, &vk))
        {
            qWarning().noquote() << "could not register the toggle-interaction shortcut"
                                 << keySequence << "-- not a single key with modifiers RegisterHotKey understands";
            return;
        }
        if (!RegisterHotKey(nullptr, kToggleInteractionId, mods, vk))
            qWarning().noquote() << "RegisterHotKey failed for the toggle-interaction shortcut" << keySequence
                                 << "(GetLastError =" << GetLastError() << ") -- likely already claimed by another application";
    }

    void registerPushToTalk(const QString &keySequence, const QString &mode)
    {
        m_pushToTalkMode = mode;
        UnregisterHotKey(nullptr, kPushToTalkId);
        m_releasePoll.stop();
        m_pushToTalkVk = 0;
        UINT mods = 0, vk = 0;
        if (!parseHotkey(keySequence, &mods, &vk))
        {
            qWarning().noquote() << "could not register the push-to-talk shortcut"
                                 << keySequence << "-- not a single key with modifiers RegisterHotKey understands";
            return;
        }
        if (!RegisterHotKey(nullptr, kPushToTalkId, mods, vk))
        {
            qWarning().noquote() << "RegisterHotKey failed for the push-to-talk shortcut" << keySequence
                                 << "(GetLastError =" << GetLastError() << ") -- likely already claimed by another application";
        }
        else
        {
            m_pushToTalkVk = vk;
        }
    }

    bool nativeEventFilter(const QByteArray &eventType, void *message, qintptr * /*result*/) override
    {
        if (eventType != "windows_generic_MSG")
            return false;
        const auto *msg = static_cast<const MSG *>(message);
        if (msg->message != WM_HOTKEY)
            return false;
        if (msg->wParam == kToggleInteractionId)
        {
            emit m_owner->toggleInteractionTriggered();
        }
        else if (msg->wParam == kPushToTalkId)
        {
            if (m_pushToTalkMode == QStringLiteral("toggle"))
            {
                emit m_owner->pushToTalkToggled();
            }
            else
            {
                emit m_owner->pushToTalkPressed();
                if (m_pushToTalkVk != 0)
                    m_releasePoll.start();
            }
        }
        return false; // other filters/Qt itself still get to see this message
    }

private:
    void pollRelease()
    {
        if (m_pushToTalkVk == 0 || !(GetAsyncKeyState(static_cast<int>(m_pushToTalkVk)) & 0x8000))
        {
            m_releasePoll.stop();
            emit m_owner->pushToTalkReleased();
        }
    }

    ShortcutManager *m_owner;
    QTimer m_releasePoll;
    QString m_pushToTalkMode = QStringLiteral("hold");
    UINT m_pushToTalkVk = 0;
};

ShortcutManager::ShortcutManager(QObject *parent) : QObject(parent), m_windowsImpl(new WindowsImpl(this))
{
}

ShortcutManager::~ShortcutManager()
{
    delete m_windowsImpl;
}

void ShortcutManager::registerToggleInteraction(const QString &keySequence)
{
    m_windowsImpl->registerToggleInteraction(keySequence);
}

void ShortcutManager::registerPushToTalk(const QString &keySequence, const QString &mode)
{
    m_pushToTalkMode = mode;
    m_windowsImpl->registerPushToTalk(keySequence, mode);
}
