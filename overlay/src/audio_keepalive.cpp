#include "audio_keepalive.h"

#include <QAudioFormat>
#include <QAudioSink>
#include <QAudioDevice>
#include <QDebug>
#include <QMediaDevices>
#include <cstring>

SilentAudioSource::SilentAudioSource(char fill, QObject *parent) : QIODevice(parent), m_fill(fill)
{
    open(QIODevice::ReadOnly);
}

qint64 SilentAudioSource::readData(char *data, qint64 maxlen)
{
    std::memset(data, m_fill, static_cast<size_t>(maxlen));
    return maxlen;
}

qint64 SilentAudioSource::writeData(const char *, qint64)
{
    return -1;
}

AudioKeepAlive::AudioKeepAlive() = default;

AudioKeepAlive::~AudioKeepAlive()
{
    stop();
}

void AudioKeepAlive::start()
{
    if (m_sink)
        return;

    // Digital silence, so the content doesn't matter -- but the device does:
    // WASAPI hands Qt only the mixer's own format, and QAudioSink refuses
    // anything else ("QAudioFormat not supported by QAudioDevice"). Use the
    // device's preferred format rather than a cheap one of our own.
    const QAudioDevice device = QMediaDevices::defaultAudioOutput();
    if (device.isNull()) {
        qWarning() << "AudioKeepAlive: no default audio output device";
        return;
    }
    QAudioFormat format = device.preferredFormat();
    qInfo() << "AudioKeepAlive: default output" << device.description() << "format" << format.sampleRate() << "Hz,"
            << format.channelCount() << "ch, sample format" << static_cast<int>(format.sampleFormat());

    m_source = std::make_unique<SilentAudioSource>(format.sampleFormat() == QAudioFormat::UInt8 ? char(0x80) : char(0));
    m_sink = std::make_unique<QAudioSink>(device, format);
    m_sink->setVolume(0.0);
    m_sink->start(m_source.get());
}

void AudioKeepAlive::stop()
{
    if (!m_sink)
        return;
    m_sink->stop();
    m_sink.reset();
    m_source.reset();
}
