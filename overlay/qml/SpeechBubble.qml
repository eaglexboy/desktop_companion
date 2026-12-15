// A click-through text bubble that follows the avatar and shows what is being
// said. It is its own layer-shell surface rather than part of the avatar's
// window: the avatar window must stay exactly the avatar footprint (daemon
// placement, the daemon's own-window rejection, and the input bar all depend
// on that), and a bubble needs room above or below it.
import QtQuick
import QtQuick.Window
import Deskmate

Window {
    id: bubble

    // --- inputs, set by Main.qml ------------------------------------------
    property string text: ""
    property bool enabled: true      // [presence] show_speech_bubble
    property bool avatarHidden: false
    property bool rtl: false         // the reply's language reads right-to-left
    // Fallbacks only; Main.qml binds these to the configured avatar size.
    property int avatarWidth: 240
    property int avatarHeight: 240

    // --- geometry, set via place() ----------------------------------------
    property string anchoredScreenName: ""
    property real avatarLeft: 0      // avatar position relative to its output
    property real avatarTop: 0
    property real outputWidth: 1920
    property real outputHeight: 1080
    property bool suspended: false   // true only while re-homing to another output

    readonly property int gap: 6
    readonly property int bubbleWidth: Math.max(avatarWidth + 40, 260)
    readonly property real wantLeft: Math.min(Math.max(avatarLeft + (avatarWidth - bubbleWidth) / 2, 0), Math.max(outputWidth - bubbleWidth, 0))
    // Above the avatar when it fits, otherwise below it (avatar near the top of the screen).
    readonly property bool above: avatarTop - height - gap >= 0

    width: bubbleWidth
    height: body.height
    color: "transparent"
    // See Main.qml's flags line: Tool | WindowStaysOnTopHint is the Windows
    // stand-in for the always-on-top LayerOverlay layer SurfaceHost sets on Linux.
    flags: Qt.FramelessWindowHint | (Qt.platform.os === "windows" ? (Qt.Tool | Qt.WindowStaysOnTopHint) : 0)
    transientParent: null   // a layer-shell surface cannot have a parent window
    visible: enabled && !suspended && !avatarHidden && text !== ""

    SurfaceHost {
        id: surfaceHost
        window: bubble
        marginLeft: bubble.wantLeft
        marginTop: bubble.above ? bubble.avatarTop - bubble.height - bubble.gap : bubble.avatarTop + bubble.avatarHeight + bubble.gap
    }

    WindowMaskHelper {
        id: maskHelper
    }

    // Click-through, so the bubble never intercepts a click meant for
    // whatever is underneath it. On Linux this is WindowMaskHelper's 1x1
    // *input* region (an *empty* mask means "no mask" to Qt, i.e. the
    // whole window would swallow clicks) -- a Wayland surface's input
    // region is a separate protocol concept from its painted content, so
    // that mask never touches what gets drawn. On Windows, QWindow::
    // setMask() is SetWindowRgn, which governs BOTH input hit-testing AND
    // the painted region -- confirmed live, it clipped the whole bubble
    // down to one invisible pixel instead of just making it click-through.
    // surfaceHost.clickThrough (WS_EX_TRANSPARENT; see surface_host.h) is
    // the Windows-correct equivalent: click-through without clipping.
    // Both need re-applying whenever the surface is recreated, so re-apply
    // on every show.
    onVisibleChanged: if (visible) {
        if (Qt.platform.os === "windows")
            surfaceHost.clickThrough = true;
        else
            maskHelper.applyMask(bubble, 1, 1);
    }

    // Re-homing to another output = destroy surface, repoint, recreate. The
    // `suspended` flag (rather than assigning `visible`) keeps the visible
    // binding intact. Moves the surface to its new output BEFORE the
    // geometry properties change -- same order Main.qml's own re-homing
    // uses for the avatar itself, and for the same reason: avatarLeft/
    // outputWidth etc. changing first would recompute marginLeft/marginTop
    // (and so SurfaceHost::apply()) against the OLD screen's geometry with
    // the NEW output's dimensions, landing the window at a wrong position
    // until the next, unrelated geometry change happened to correct it.
    function place(screenName, left, top, outW, outH) {
        if (anchoredScreenName !== screenName) {
            suspended = true;
            surfaceHost.moveToScreen(screenName);
            anchoredScreenName = screenName;
            suspended = false;
        }
        avatarLeft = left;
        avatarTop = top;
        outputWidth = outW;
        outputHeight = outH;
    }

    Rectangle {
        id: body
        width: parent.width
        height: label.implicitHeight + 20
        radius: 12
        color: "#f4f4fa"
        border.color: "#9a9ac0"
        border.width: 2
        // Mirrors alignment and flow for a right-to-left reply; Text's own
        // bidirectional layout handles embedded left-to-right words.
        LayoutMirroring.enabled: bubble.rtl
        LayoutMirroring.childrenInherit: true

        Text {
            id: label
            x: 12
            y: 10
            width: parent.width - 24
            text: bubble.text
            horizontalAlignment: bubble.rtl ? Text.AlignRight : Text.AlignLeft
            wrapMode: Text.Wrap
            color: "#1e1e28"
            font.pixelSize: 14
            lineHeight: 1.1
        }
    }
}
