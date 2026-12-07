// WebSocket client for the brain daemon's /ws/overlay channel -- see
// brain/ipc/server.py (OverlayHub) for the authoritative message shapes.
// Reconnects with backoff so the overlay stays alive and just keeps
// retrying if the brain daemon isn't up yet or restarts.
#pragma once

#include <QByteArray>
#include <QObject>
#include <QQmlEngine>
#include <QString>
#include <QTimer>
#include <QVariantList>
#include <QVariantMap>
#include <QWebSocket>

class QJsonObject;

class IpcClient : public QObject
{
    Q_OBJECT
    QML_ELEMENT
    QML_UNCREATABLE("Created by main.cpp")
    Q_PROPERTY(bool connected READ isConnected NOTIFY connectedChanged)

public:
    explicit IpcClient(QObject *parent = nullptr);

    void connectToBrain(const QString &host, int port, const QString &clientId);
    bool isConnected() const { return m_connected; }

    // --- client -> daemon events ---
    Q_INVOKABLE void sendUserTextInput(const QString &text);
    Q_INVOKABLE void sendInteractionState(const QString &state); // "active" | "idle"
    Q_INVOKABLE void sendAssetSwapResult(bool ok, int version, const QString &error);
    Q_INVOKABLE void sendSpeechFinished(const QString &utteranceId);
    Q_INVOKABLE void sendAudioStreamStart(const QString &streamId);
    Q_INVOKABLE void sendAudioStreamChunk(const QString &streamId, int seq, const QByteArray &pcm16le);
    Q_INVOKABLE void sendAudioStreamEnd(const QString &streamId);
    // The user's click on a permission question: "allow_once" | "always_allow" | "deny".
    Q_INVOKABLE void sendPermissionResponse(const QString &requestId, const QString &decision);
    // The user asks for the companion's running task(s) to stop (tray menu).
    Q_INVOKABLE void sendTaskCancel();

signals:
    void connectedChanged();
    // Fired once per connection after the hello/welcome handshake
    // completes. `manifest`/`config` are the welcome payload's own
    // sub-objects; `assetDir` is where glb_filename values from the
    // manifest resolve relative to.
    void welcomeReceived(const QVariantMap &manifest, const QVariantMap &config, const QString &assetDir);
    void chatResponseReceived(const QVariantMap &payload);
    // x, y are top-left offsets within `screenName`'s own output; hidden
    // means "tuck away, unavoidable fullscreen overlap".
    void positionChanged(int x, int y, const QString &screenName, int durationMs, bool hidden);
    void speechReceived(const QVariantMap &payload);
    void hotReloadAsset(const QVariantMap &manifest, const QString &glbUrl);
    void statusUpdateReceived(const QVariantMap &payload);
    // stage: designing | building | done | staged | failed (see brain/evolution.py)
    void appearanceProgressReceived(const QVariantMap &payload);
    void moodUpdateReceived(const QVariantMap &payload);
    void gestureReceived(const QVariantMap &payload);
    void configUpdateReceived(const QVariantMap &payload);
    // request_id, kind, title, lines, choices, expires_in_s (see brain/skills/approval.py)
    void permissionRequested(const QVariantMap &payload);
    // That question is over, however it ended: request_id, decision, how
    void permissionResolved(const QVariantMap &payload);
    // A background task is working: task_id, description, percent (see brain/agents/manager.py)
    void taskProgressReceived(const QVariantMap &payload);
    // It ended: task_id, status (completed | failed | cancelled), summary, error
    void taskCompleteReceived(const QVariantMap &payload);

private slots:
    void onConnected();
    void onDisconnected();
    void onTextMessageReceived(const QString &message);
    void tryReconnect();

private:
    void sendEnvelope(const QString &type, const QJsonObject &payload);
    void sendHello();
    void handleEnvelope(const QString &type, const QVariantMap &payload);

    QWebSocket m_socket;
    QString m_host;
    int m_port = 8765;
    QString m_clientId;
    bool m_connected = false;
    QTimer m_reconnectTimer;
};
