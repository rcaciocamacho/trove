import QtQuick

// Barra de acento con el degradado del prompt de zsh (tema de la casa):
// rosa -> malva -> azul -> turquesa -> verde. Se coloca en la cabecera del popup.
Rectangle {
    id: barra
    height: 3
    radius: 2
    opacity: 0.9
    gradient: Gradient {
        orientation: Gradient.Horizontal
        GradientStop { position: 0.00; color: "#f5c2e7" }
        GradientStop { position: 0.25; color: "#cba6f7" }
        GradientStop { position: 0.50; color: "#89b4fa" }
        GradientStop { position: 0.75; color: "#94e2d5" }
        GradientStop { position: 1.00; color: "#a6e22e" }
    }
}
