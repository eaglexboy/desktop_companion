// Bootstrap only. Layer-shell surface properties (which layer, anchors,
// margins, keyboard interactivity) are set declaratively in QML via the
// `org.kde.layershell` import on the root Window -- see qml/Main.qml.
// LayerShellQt::Shell::useLayerShell() is intentionally not called here:
// it has been unnecessary since Qt 6.5, and calling it just produces dead
// code plus a deprecation warning on current Qt/LayerShellQt versions.
#include <QApplication>
#include <QGuiApplication>
#include <QQmlApplicationEngine>
#include <QQmlContext>
#include <QScreen>
#include <QTimer>

#include "audio_capture.h"
#include "ipc_client.h"
#include "log_setup.h"
#include "shortcut_manager.h"
#ifdef Q_OS_WIN
#include "audio_keepalive.h"
#include "tray_icon_manager.h"
#endif

int main(int argc, char *argv[])
{
    installRotatingFileLog();

    // QApplication (not QGuiApplication): the system tray icon's menu
    // (Qt.labs.platform) is widget-based and aborts at startup without it.
    QApplication app(argc, argv);
    app.setApplicationName(QStringLiteral("deskmate-overlay"));
    app.setOrganizationName(QStringLiteral("deskmate"));
    // When every display disappears (screen lock / DPMS), the compositor
    // destroys the layer-shell surfaces and Qt would see "last window closed"
    // and quit -- cleanly, so a restart-on-failure policy never revived it and
    // the companion silently vanished. Stay alive; the tray icon's Quit is the
    // only deliberate way out.
    app.setQuitOnLastWindowClosed(false);

    // Loopback-only, non-personal defaults; matches brain/config.py's
    // server.host/server.port. Override for local testing without
    // touching the build.
    const QString ipcHost = qEnvironmentVariable("DESKMATE_IPC_HOST", "127.0.0.1");
    const int ipcPort = qEnvironmentVariable("DESKMATE_IPC_PORT", "8765").toInt();
    const QString clientId = qEnvironmentVariable("DESKMATE_CLIENT_ID", "desktop_primary");

    IpcClient ipc;
    AudioCapture audioCapture;
    ShortcutManager shortcuts;
#ifdef Q_OS_WIN
    // Qt.labs.platform's SystemTrayIcon (used in Main.qml on other platforms) does not
    // reliably show its context menu on Windows -- see docs/ADR_WINDOWS_PORT.md. This
    // native QSystemTrayIcon/QMenu wrapper replaces it there.
    TrayIconManager trayIcon;
    // Keeps the companion's Volume Mixer slider present the whole time the
    // overlay runs, instead of only while it's mid-sentence -- see
    // audio_keepalive.h.
    AudioKeepAlive audioKeepAlive;
    audioKeepAlive.start();
#endif

    QQmlApplicationEngine engine;
    // qml/Main.qml's currentLookPath resolution needs a real value, which
    // only exists once the daemon's `welcome` handshake hands us its real
    // asset_dir.
    engine.rootContext()->setContextProperty(QStringLiteral("dataDir"), QString());
    // Testing only: DESKMATE_SIT_TEST_SECONDS makes the companion sit after that many idle seconds, for as long.
    engine.rootContext()->setContextProperty(QStringLiteral("testSitSeconds"),
                                             qEnvironmentVariableIntValue("DESKMATE_SIT_TEST_SECONDS"));
    // Likewise DESKMATE_SLEEP_TEST_SECONDS (lie down and sleep after that many idle seconds) and
    // DESKMATE_WORKOUT_TEST_SECONDS (work out after that many).
    engine.rootContext()->setContextProperty(QStringLiteral("testSleepSeconds"),
                                             qEnvironmentVariableIntValue("DESKMATE_SLEEP_TEST_SECONDS"));
    engine.rootContext()->setContextProperty(QStringLiteral("testWorkoutSeconds"),
                                             qEnvironmentVariableIntValue("DESKMATE_WORKOUT_TEST_SECONDS"));
    // And DESKMATE_ATTENTION_TEST_SECONDS (ask for attention every that many seconds).
    engine.rootContext()->setContextProperty(QStringLiteral("testAttentionSeconds"),
                                             qEnvironmentVariableIntValue("DESKMATE_ATTENTION_TEST_SECONDS"));

    // And DESKMATE_FRAME_DUMP_DIR: after each model loads, a picture of the avatar alone (not the screen) is
    // saved there every 120 ms for seven seconds, with whether it is hidden in the name, to look at what a
    // load shows.
    engine.rootContext()->setContextProperty(QStringLiteral("testFrameDumpDir"),
                                             qEnvironmentVariable("DESKMATE_FRAME_DUMP_DIR"));

    QObject::connect(&ipc, &IpcClient::welcomeReceived, &engine,
                     [&engine](const QVariantMap &, const QVariantMap &, const QString &assetDir)
                     {
                         engine.rootContext()->setContextProperty(QStringLiteral("dataDir"), assetDir);
                     });

    QObject::connect(
        &engine, &QQmlApplicationEngine::objectCreationFailed, &app,
        []()
        { QCoreApplication::exit(-1); }, Qt::QueuedConnection);

    QVariantMap initialProps{
        {QStringLiteral("ipc"), QVariant::fromValue(&ipc)},
        {QStringLiteral("audioCapture"), QVariant::fromValue(&audioCapture)},
        {QStringLiteral("shortcutManager"), QVariant::fromValue(&shortcuts)},
    };
#ifdef Q_OS_WIN
    initialProps.insert(QStringLiteral("trayIconManager"), QVariant::fromValue(&trayIcon));
#endif
    engine.setInitialProperties(initialProps);
    engine.loadFromModule("Deskmate", "Main");

    // Outputs coming back (unlock / wake): ask the QML side to re-show and
    // re-place the avatar. Debounced -- outputs appear one at a time.
    QTimer displayRecovery;
    displayRecovery.setSingleShot(true);
    displayRecovery.setInterval(600);
    QObject::connect(&displayRecovery, &QTimer::timeout, &app, [&engine]()
                     {
        if (!engine.rootObjects().isEmpty())
            QMetaObject::invokeMethod(engine.rootObjects().first(), "recoverDisplay"); });
    QObject::connect(&app, &QGuiApplication::screenAdded, &displayRecovery, qOverload<>(&QTimer::start));

    ipc.connectToBrain(ipcHost, ipcPort, clientId);

    return app.exec();
}
