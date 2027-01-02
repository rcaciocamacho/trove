import QtQuick
import org.kde.kirigami as Kirigami

// Barra de acento: degradado del color de acento del sistema, que sigue al fondo de
// pantalla (accentColorFromWallpaper). Se coloca en la cabecera del popup.
Rectangle {
    id: barra
    height: 3
    radius: 2
    opacity: 0.9
    gradient: Gradient {
        orientation: Gradient.Horizontal
        GradientStop { position: 0.00; color: Qt.lighter(Kirigami.Theme.focusColor, 1.30) }
        GradientStop { position: 0.50; color: Kirigami.Theme.focusColor }
        GradientStop { position: 1.00; color: Qt.darker(Kirigami.Theme.focusColor, 1.10) }
    }
}
