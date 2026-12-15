#include "audio_keepalive.h"

#include <QAudioFormat>
#include <QAudioSink>
#include <QMediaDevices>
#include <cstring>

SilentAudioSource::SilentAudioSource(QObject *parent) : QIODevice(parent)
{
    open(QIODevice::ReadOnly);
}

qint64 SilentAudioSource::readData(char *data, qint64 maxlen)
{
    std::memset(data, 0, static_cast<size_t>(maxlen));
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

    // The format itself doesn't matter -- it's digital silence -- so pick
    // something cheap to generate and transport.
    QAudioFormat format;
    format.setSampleRate(8000);
    format.setChannelCount(1);
    format.setSampleFormat(QAudioFormat::Int16);

    m_source = std::make_unique<SilentAudioSource>();
    m_sink = std::make_unique<QAudioSink>(QMediaDevices::defaultAudioOutput(), format);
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
