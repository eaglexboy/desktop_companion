cmake_minimum_required(VERSION 3.21)
project(deskmate_overlay LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_AUTOMOC ON)
# Lets editors (clangd, the C/C++ extension) find the Qt include paths: build/compile_commands.json.
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

# Writes overlay/.qmlls.ini pointing at the build folder, so qmlls (the editor's QML language server) can
# find the generated Deskmate module.
set(QT_QML_GENERATE_QMLLS_INI ON)

find_package(Qt6 REQUIRED COMPONENTS Core Gui Widgets Qml Quick Quick3D Quick3DAssetUtils QuickControls2 WebSockets Multimedia Test)
if(NOT WIN32)
    # The LayerShellQt CMake package provides the target LayerShellQt::Interface.
    # Neither it nor KF6GlobalAccel exist outside Linux/KDE -- surface_host.h
    # and shortcut_manager.h have a Windows-native backend instead (see
    # src/surface_host_windows.cpp, src/shortcut_manager_windows.cpp).
    find_package(LayerShellQt REQUIRED)
    # KF6GlobalAccel: the documented C++ API shortcut_manager_linux.cpp uses to
    # register global hotkeys with org.kde.kglobalaccel, in place of hand-rolling
    # raw QDBusInterface calls against doRegister/setShortcutKeys and guessing at
    # their undocumented flag semantics (see shortcut_manager.h).
    find_package(KF6GlobalAccel REQUIRED)
endif()

qt_standard_project_setup(REQUIRES 6.5)

include(FetchContent)
# An immediate fallback source if Qt's RuntimeLoader exhibits driver-level
# morph/animation-blending defects. Not linked into any target below --
# kept declared, not wired up, so it's one `target_link_libraries` line
# away from being used if a given driver stack ever needs it.
FetchContent_Declare(tinygltf
    GIT_REPOSITORY https://github.com/syoyo/tinygltf.git
    GIT_TAG v2.9.3
)
FetchContent_Populate(tinygltf)

qt_add_executable(deskmate_overlay WIN32
    src/main.cpp
    src/viseme_math.cpp
    src/viseme_math.h
    src/avatar_controller.cpp
    src/avatar_controller.h
    src/ipc_client.cpp
    src/ipc_client.h
    src/audio_capture.cpp
    src/audio_capture.h
    src/shortcut_manager.h
    src/window_mask_helper.cpp
    src/window_mask_helper.h
    src/surface_host.cpp
    src/surface_host.h
    src/glb_sanitizer.cpp
    src/glb_sanitizer.h
    src/log_setup.cpp
    src/log_setup.h
)

if(WIN32)
    # app.rc embeds assets/icons/robot.ico as the .exe's own icon resource
    # (Explorer, Alt-Tab, taskbar) -- windres via CMake's RC language.
    enable_language(RC)
    target_sources(deskmate_overlay PRIVATE src/shortcut_manager_windows.cpp src/surface_host_windows.cpp src/tray_icon_manager.h src/tray_icon_manager_windows.cpp src/audio_keepalive.h src/audio_keepalive.cpp assets/icons/app.rc)
else()
    target_sources(deskmate_overlay PRIVATE src/shortcut_manager_linux.cpp src/surface_host_linux.cpp)
endif()

qt_add_qml_module(deskmate_overlay
    URI Deskmate
    VERSION 1.0
    QML_FILES
        qml/Main.qml
        qml/Avatar3D.qml
        qml/InteractionBar.qml
        qml/SoundWaves.qml
        qml/SpeechBubble.qml
        qml/AppearanceStatus.qml
        qml/IdleBehaviors.qml
        qml/PermissionPrompt.qml
    RESOURCES
        assets/placeholder/look.glb
        assets/icons/robot.png
)

# Required for qt_add_qml_module's generated qmltyperegistrations.cpp,
# which includes each QML_ELEMENT header via angle brackets
# (__has_include(<avatar_controller.h>)) -- those only resolve through the
# compiler's include *search path*, not source-relative paths, so src/
# must be on it.
target_include_directories(deskmate_overlay PRIVATE src)

target_link_libraries(deskmate_overlay PRIVATE
    Qt6::Core
    Qt6::Gui
    Qt6::Widgets
    Qt6::Qml
    Qt6::Quick
    Qt6::Quick3D
    Qt6::Quick3DAssetUtils
    Qt6::QuickControls2
    Qt6::WebSockets
    Qt6::Multimedia
)

if(WIN32)
    # RegisterHotKey/GetAsyncKeyState/GetWindowLongPtr etc. (shortcut_manager_windows.cpp,
    # surface_host_windows.cpp). MinGW links user32 by default for most Win32 API, but not
    # reliably enough to leave implicit for calls made directly from our own sources.
    target_link_libraries(deskmate_overlay PRIVATE user32)
else()
    target_link_libraries(deskmate_overlay PRIVATE
        LayerShellQt::Interface
        KF6::GlobalAccel
    )
endif()

# `assets/placeholder/look.glb` is the seed character, generated via the
# Blender pipeline:
#   blender --background --factory-startup --python ../blender/generator.py -- \
#     --spec ../examples/sample_look.json --out assets/placeholder/look.glb

enable_testing()
add_subdirectory(tests)
