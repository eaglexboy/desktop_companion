// Native Windows system tray icon and context menu (QSystemTrayIcon/QMenu), used instead of
// Qt.labs.platform's SystemTrayIcon on Windows -- that module's context menu does not reliably
// appear there on right-click (see docs/ADR_WINDOWS_PORT.md's 2026-12-10 entry). Linux keeps
// using Qt.labs.platform directly from QML; this class is Windows-only (see CMakeLists.txt's
// WIN32-guarded target_sources) and is wired into Main.qml only when Qt.platform.os is
// "windows".
#pragma once

#include <QObject>
#include <QString>

class QSystemTrayIcon;
class QMenu;
class QAction;

class TrayIconManager : public QObject
{
    Q_OBJECT
    Q_PROPERTY(QString tooltip READ tooltip WRITE setTooltip NOTIFY tooltipChanged)
    Q_PROPERTY(QString showText READ showText WRITE setShowText NOTIFY showTextChanged)
    Q_PROPERTY(QString talkText READ talkText WRITE setTalkText NOTIFY talkTextChanged)
    Q_PROPERTY(QString stopText READ stopText WRITE setStopText NOTIFY stopTextChanged)
    Q_PROPERTY(bool stopVisible READ stopVisible WRITE setStopVisible NOTIFY stopVisibleChanged)
    Q_PROPERTY(QString quitText READ quitText WRITE setQuitText NOTIFY quitTextChanged)

public:
    explicit TrayIconManager(QObject *parent = nullptr);
    ~TrayIconManager() override;

    QString tooltip() const { return m_tooltip; }
    void setTooltip(const QString &text);

    QString showText() const { return m_showText; }
    void setShowText(const QString &text);

    QString talkText() const { return m_talkText; }
    void setTalkText(const QString &text);

    QString stopText() const { return m_stopText; }
    void setStopText(const QString &text);

    bool stopVisible() const { return m_stopVisible; }
    void setStopVisible(bool visible);

    QString quitText() const { return m_quitText; }
    void setQuitText(const QString &text);

signals:
    void activated(); // left-click or double-click: bring the companion up
    void showRequested();
    void talkToggleRequested();
    void stopRequested();
    void quitRequested();
    void tooltipChanged();
    void showTextChanged();
    void talkTextChanged();
    void stopTextChanged();
    void stopVisibleChanged();
    void quitTextChanged();

private:
    QSystemTrayIcon *m_tray;
    QMenu *m_menu;
    QAction *m_showAction;
    QAction *m_talkAction;
    QAction *m_stopAction;
    QAction *m_quitAction;
    QString m_tooltip;
    QString m_showText;
    QString m_talkText;
    QString m_stopText;
    bool m_stopVisible = false;
    QString m_quitText;
};
