// The question "may this skill do that?" (brain/skills/approval.py), answered
// with a click here or by typing the answer into the input bar. It stays until
// answered. Its own layer-shell surface beside the avatar, shown even when
// the avatar is hidden, and never given the keyboard: a key pressed while
// typing elsewhere must not be able to approve anything.
//
// Everything shown comes from the daemon and may name files or skills written
// by others, so it is drawn as plain text. A question brings its own button
// labels, in the language of its words, so one question is never half and half.
pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Window
import Deskmate

Window {
    id: prompt

    // decision: "allow_once" | "always_allow" | "deny"
    signal answered(string requestId, string decision)

    // --- inputs, set by Main.qml ------------------------------------------
    property int avatarWidth: 240
    property int avatarHeight: 240
    property string anchoredScreenName: ""
    property real avatarLeft: 0
    property real avatarTop: 0
    property real outputWidth: 1920
    property real outputHeight: 1080
    property bool suspended: false   // true only while re-homing to another output

    // --- the questions waiting, oldest first ------------------------------
    property var queue: []
    readonly property var current: queue.length > 0 ? queue[0] : null
    readonly property string currentId: current ? current.request_id : ""
    // A question that has only just appeared does not take clicks, so that a
    // click meant for something else cannot answer it.
    property bool armed: false
    property int armDelayMs: 800

    function add(payload) {
        if (!payload.request_id || queue.some(q => q.request_id === payload.request_id))
            return;
        queue = queue.concat([payload]);
    }
    function remove(requestId) {
        queue = queue.filter(q => q.request_id !== requestId);
    }
    function clear() {
        queue = [];
    }
    function choose(decision) {
        if (!armed || !current)
            return;
        const requestId = currentId;
        remove(requestId);
        answered(requestId, decision);
    }
    // `english` shows for a question that came without labels.
    function label(key, english) {
        return current && current.labels && current.labels[key] || english;
    }
    function offers(decision) {
        return current !== null && Array.from(current.choices || []).indexOf(decision) >= 0;
    }
    onCurrentIdChanged: {
        armed = false;
        details.contentY = 0;
        if (currentId !== "")
            armTimer.restart();
    }

    Timer {
        id: armTimer
        interval: prompt.armDelayMs
        onTriggered: prompt.armed = true
    }

    // --- geometry ----------------------------------------------------------
    readonly property int gap: 6
    readonly property bool above: avatarTop - height - gap >= 0
    width: 380
    height: body.height
    color: "transparent"
    // See Main.qml's flags line: Tool | WindowStaysOnTopHint is the Windows
    // stand-in for the always-on-top LayerOverlay layer SurfaceHost sets on Linux.
    flags: Qt.FramelessWindowHint | (Qt.platform.os === "windows" ? (Qt.Tool | Qt.WindowStaysOnTopHint) : 0)
    transientParent: null
    visible: current !== null && !suspended

    SurfaceHost {
        id: surfaceHost
        window: prompt
        marginLeft: Math.round(Math.min(Math.max(prompt.avatarLeft + (prompt.avatarWidth - prompt.width) / 2, 0), Math.max(prompt.outputWidth - prompt.width, 0)))
        marginTop: Math.round(prompt.above ? prompt.avatarTop - prompt.height - prompt.gap : Math.max(0, Math.min(prompt.avatarTop + prompt.avatarHeight + prompt.gap, prompt.outputHeight - prompt.height)))
    }

    // Moves the surface to its new output BEFORE the geometry properties
    // change -- same order Main.qml's own re-homing uses for the avatar
    // itself (and SpeechBubble.qml's own place(), same reason): changing
    // avatarLeft/outputWidth etc. first would recompute marginLeft/marginTop
    // against the OLD screen's geometry with the NEW output's dimensions,
    // landing the window at a wrong position until the next, unrelated
    // geometry change happened to correct it.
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

    component Choice: Rectangle {
        id: choice
        property string label: ""
        property bool active: true
        signal picked
        width: caption.implicitWidth + 24
        height: 32
        radius: 6
        opacity: active ? 1 : 0.4
        color: area.containsMouse && active ? "#55557a" : "#3a3a52"
        Text {
            id: caption
            anchors.centerIn: parent
            text: choice.label
            color: "white"
            font.pixelSize: 13
        }
        MouseArea {
            id: area
            anchors.fill: parent
            hoverEnabled: true
            enabled: choice.active
            onClicked: choice.picked()
        }
    }

    Rectangle {
        id: body
        width: parent.width
        height: column.implicitHeight + 24
        radius: 12
        color: "#f4f4fa"
        border.color: "#c07a20"
        border.width: 2
        // a question in a right-to-left language
        LayoutMirroring.enabled: prompt.current !== null && prompt.current.rtl === true
        LayoutMirroring.childrenInherit: true

        Column {
            id: column
            x: 12
            y: 12
            width: parent.width - 24
            spacing: 8

            Text {
                width: parent.width
                text: prompt.current ? prompt.current.title : ""
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: "#1e1e28"
                font.pixelSize: 15
                font.bold: true
            }

            Flickable {
                id: details
                width: parent.width
                height: Math.min(contentHeight, 220)
                contentWidth: width
                contentHeight: list.implicitHeight
                clip: true
                boundsBehavior: Flickable.StopAtBounds
                // Allowing waits until everything has been on screen.
                readonly property bool allShown: contentY + height >= contentHeight - 1
                function pageDown() {
                    // a little of the last page stays, so no line is jumped over
                    contentY = Math.min(contentY + height - 24, contentHeight - height);
                }

                Column {
                    id: list
                    width: details.width
                    spacing: 4
                    Repeater {
                        model: prompt.current ? prompt.current.lines : []
                        Text {
                            required property string modelData
                            width: list.width
                            text: "• " + modelData
                            textFormat: Text.PlainText
                            wrapMode: Text.WrapAtWordBoundaryOrAnywhere
                            color: "#1e1e28"
                            font.pixelSize: 13
                        }
                    }
                }
            }

            Text {
                width: parent.width
                text: (details.allShown ? "" : prompt.label("scroll", "Scroll to see the rest.") + " ") + prompt.label("answer", "Click, or type yes or no.") + (prompt.queue.length > 1 ? " " + prompt.label("waiting", "{count} more waiting.").replace("{count}", prompt.queue.length - 1) : "")
                wrapMode: Text.Wrap
                color: "#606070"
                font.pixelSize: 11
            }

            Item {
                width: parent.width
                height: 32

                Row {
                    spacing: 8
                    Choice {
                        label: prompt.label("deny", "Deny")
                        active: prompt.armed
                        onPicked: prompt.choose("deny")
                    }
                    Choice {
                        label: prompt.label("allow_once", "Allow once")
                        visible: prompt.offers("allow_once")
                        active: prompt.armed && details.allShown
                        onPicked: prompt.choose("allow_once")
                    }
                    Choice {
                        label: prompt.label("always_allow", "Always allow")
                        visible: prompt.offers("always_allow")
                        active: prompt.armed && details.allShown
                        onPicked: prompt.choose("always_allow")
                    }
                }

                // That there is more to read, where it is hard to miss: the small
                // line above is, after a few questions.
                Rectangle {
                    id: more
                    anchors.right: parent.right
                    anchors.verticalCenter: parent.verticalCenter
                    width: 32
                    height: 32
                    radius: 16
                    visible: !details.allShown
                    color: moreArea.containsMouse ? "#d99438" : "#c07a20"
                    Text {
                        id: arrow
                        anchors.horizontalCenter: parent.horizontalCenter
                        y: 6
                        text: "\u25bc"
                        color: "white"
                        font.pixelSize: 14
                        SequentialAnimation on y {
                            running: more.visible && prompt.visible
                            loops: Animation.Infinite
                            NumberAnimation {
                                to: 8
                                duration: 450
                                easing.type: Easing.InOutSine
                            }
                            NumberAnimation {
                                to: 4
                                duration: 450
                                easing.type: Easing.InOutSine
                            }
                        }
                    }
                    MouseArea {
                        id: moreArea
                        anchors.fill: parent
                        hoverEnabled: true
                        onClicked: details.pageDown()
                    }
                }
            }
        }
    }
}
