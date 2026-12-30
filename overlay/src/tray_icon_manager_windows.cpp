#include "tray_icon_manager.h"

#include <QAction>
#include <QIcon>
#include <QMenu>
#include <QSystemTrayIcon>

TrayIconManager::TrayIconManager(QObject *parent)
    : QObject(parent), m_tray(new QSystemTrayIcon(this)), m_menu(new QMenu()),
      m_showAction(m_menu->addAction(QString())), m_talkAction(m_menu->addAction(QString())),
      m_stopAction(m_menu->addAction(QString())), m_quitAction(nullptr)
{
    m_stopAction->setVisible(false);
    m_menu->addSeparator();
    m_quitAction = m_menu->addAction(QString());

    connect(m_showAction, &QAction::triggered, this, &TrayIconManager::showRequested);
    connect(m_talkAction, &QAction::triggered, this, &TrayIconManager::talkToggleRequested);
    connect(m_stopAction, &QAction::triggered, this, &TrayIconManager::stopRequested);
    connect(m_quitAction, &QAction::triggered, this, &TrayIconManager::quitRequested);

    // Same resource path Main.qml gives Qt.labs.platform's icon.source, minus the qrc: scheme
    // (QIcon takes a plain Qt resource path, not a QUrl).
    m_tray->setIcon(QIcon(QStringLiteral(":/qt/qml/Deskmate/assets/icons/robot.png")));
    // QSystemTrayIcon::setContextMenu() makes Qt show this menu natively on right-click (and on
    // left-click on some platforms) -- no manual popup() call needed, unlike Qt.labs.platform's
    // menu: property, which did not reliably do this on Windows.
    m_tray->setContextMenu(m_menu);
    connect(m_tray, &QSystemTrayIcon::activated, this,
            [this](QSystemTrayIcon::ActivationReason reason)
            {
                if (reason == QSystemTrayIcon::Trigger || reason == QSystemTrayIcon::DoubleClick)
                    emit activated();
            });
    m_tray->setVisible(true);
}

TrayIconManager::~TrayIconManager()
{
    // QSystemTrayIcon::setContextMenu() does not take ownership of the menu (Qt's own
    // documented behavior); m_tray itself is parented to `this` and cleaned up by Qt.
    delete m_menu;
}

void TrayIconManager::setTooltip(const QString &text)
{
    if (m_tooltip == text)
        return;
    m_tooltip = text;
    m_tray->setToolTip(text);
    emit tooltipChanged();
}

void TrayIconManager::setShowText(const QString &text)
{
    if (m_showText == text)
        return;
    m_showText = text;
    m_showAction->setText(text);
    emit showTextChanged();
}

void TrayIconManager::setTalkText(const QString &text)
{
    if (m_talkText == text)
        return;
    m_talkText = text;
    m_talkAction->setText(text);
    emit talkTextChanged();
}

void TrayIconManager::setStopText(const QString &text)
{
    if (m_stopText == text)
        return;
    m_stopText = text;
    m_stopAction->setText(text);
    emit stopTextChanged();
}

void TrayIconManager::setStopVisible(bool visible)
{
    if (m_stopVisible == visible)
        return;
    m_stopVisible = visible;
    m_stopAction->setVisible(visible);
    emit stopVisibleChanged();
}

void TrayIconManager::setQuitText(const QString &text)
{
    if (m_quitText == text)
        return;
    m_quitText = text;
    m_quitAction->setText(text);
    emit quitTextChanged();
}
