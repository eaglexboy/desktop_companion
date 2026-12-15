#include "log_setup.h"

#include <QDateTime>
#include <QDir>
#include <QFile>
#include <QStandardPaths>
#include <QTextStream>
#include <QtGlobal>

namespace
{
    // Matches brain/logsetup.py's MAX_BYTES/BACKUP_COUNT (one rotation here,
    // not three, since this process logs far less than the brain does; the
    // Admin app only ever asks for the current file, not the rotated ones).
    constexpr qint64 kMaxBytes = 5 * 1024 * 1024;

    QString logFilePath()
    {
        const QString dir = QStandardPaths::writableLocation(QStandardPaths::GenericConfigLocation) +
                            QStringLiteral("/deskmate/logs");
        QDir().mkpath(dir);
        return dir + QStringLiteral("/overlay.log");
    }

    QString levelName(QtMsgType type)
    {
        switch (type)
        {
        case QtDebugMsg:
            return QStringLiteral("DEBUG");
        case QtInfoMsg:
            return QStringLiteral("INFO");
        case QtWarningMsg:
            return QStringLiteral("WARNING");
        case QtCriticalMsg:
            return QStringLiteral("ERROR");
        case QtFatalMsg:
            return QStringLiteral("CRITICAL");
        }
        return QStringLiteral("INFO");
    }

    QFile *logFile()
    {
        static QFile *file = []()
        {
            const QString path = logFilePath();
            if (QFile::exists(path) && QFile(path).size() > kMaxBytes)
            {
                const QString rotated = path + QStringLiteral(".1");
                QFile::remove(rotated);
                QFile::rename(path, rotated);
            }
            auto *f = new QFile(path);
            f->open(QIODevice::Append | QIODevice::Text);
            return f;
        }();
        return file;
    }

    void handler(QtMsgType type, const QMessageLogContext &context, const QString &message)
    {
        // Same shape as brain/logsetup.py's LOG_FORMAT ("%(asctime)s %(levelname)s
        // %(name)s: %(message)s"), so the two look the same in the Admin app's
        // log pane even though one side is Python and the other Qt.
        const QString category = (context.category && *context.category) ? QString::fromUtf8(context.category)
                                                                         : QStringLiteral("deskmate.overlay");
        const QString line = QStringLiteral("%1 %2 %3: %4\n")
                                 .arg(QDateTime::currentDateTime().toString(QStringLiteral("yyyy-MM-dd HH:mm:ss,zzz")),
                                      levelName(type), category, message);

        QFile *file = logFile();
        if (file->isOpen())
        {
            file->write(line.toUtf8());
            file->flush();
        }
        fputs(qPrintable(line), stderr);

        if (type == QtFatalMsg)
            abort();
    }
} // namespace

void installRotatingFileLog()
{
    qInstallMessageHandler(handler);
}
