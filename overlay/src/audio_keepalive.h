// Windows only. Opens a silent QAudioSink and leaves it running for the
// overlay's whole lifetime, so the process always holds an audio session.
// Windows' Volume Mixer groups a process's sessions under one slider but
// drops that slider the moment the process has none open -- without this,
// the companion's slider flickers in and out between spoken chunks (see
// qml/Main.qml's speechPlayer, which opens a session only while playing).
// PipeWire keeps a client's stream node registered between chunks on
// Linux already, so this exists only to stand in for that on Windows.
#pragma once

#include <QIODevice>
#include <memory>

class QAudioSink;

class SilentAudioSource : public QIODevice
{
public:
    explicit SilentAudioSource(char fill = 0, QObject *parent = nullptr);

protected:
    qint64 readData(char *data, qint64 maxlen) override;
    qint64 writeData(const char *data, qint64 len) override;

private:
    char m_fill;
};

class AudioKeepAlive
{
public:
    AudioKeepAlive();
    ~AudioKeepAlive();

    void start();
    void stop();

private:
    std::unique_ptr<QAudioSink> m_sink;
    std::unique_ptr<SilentAudioSource> m_source;
};
