// Tooltip de la casa, responsive: el tamaño lo pide el contenido, no una medida fija.
//
// Cómo dimensiona Plasma un tooltipItem (libplasma, tooltipdialog.cpp): la ventana del
// tooltip toma el implicitWidth/implicitHeight del item (más el marco del tema), lo recorta
// al tamaño de la pantalla y se reajusta EN CALIENTE cuando el item emite
// implicitWidthChanged/implicitHeightChanged. No hay tamaño de tooltip que fije el usuario:
// lo único que cambia desde fuera es la fuente del sistema o la escala, y eso entra por
// Kirigami.Units.gridUnit.
//
// Por eso aquí no hay píxeles fijos: el ancho es el natural del texto con tope en 22
// gridUnits, el alto es el que pida el texto envuelto, y fuentes/márgenes salen de
// gridUnit. Al cambiar la fuente del sistema, todo se recalcula solo: sin recortes y
// sin estirar nada.
import QtQuick
import QtQuick.Layouts
import org.kde.plasma.components as PC
import org.kde.kirigami as Kirigami

Item {
    id: raiz

    property string titulo: ""
    property string texto: ""
    property color colorTexto: Kirigami.Theme.textColor

    readonly property real tope: Kirigami.Units.gridUnit * 22
    readonly property real margen: Kirigami.Units.largeSpacing
    readonly property real natural: Math.max(tit.implicitWidth, cuerpo.implicitWidth)

    // Mismo colorSet que el DefaultToolTip del shell: el fondo es el del tema (oscuro)
    Kirigami.Theme.colorSet: Kirigami.Theme.Window
    Kirigami.Theme.inherit: false

    implicitWidth: Math.min(natural, tope) + 2 * margen
    implicitHeight: contenido.implicitHeight + 2 * margen

    ColumnLayout {
        id: contenido
        x: margen
        y: margen
        width: Math.max(0, raiz.implicitWidth - 2 * margen)
        spacing: Math.round(Kirigami.Units.smallSpacing / 2)

        PC.Label {
            id: tit
            visible: text !== ""
            Layout.fillWidth: true
            text: raiz.titulo
            color: Kirigami.Theme.textColor
            font.weight: Font.DemiBold
            font.pixelSize: Math.round(Kirigami.Theme.defaultFont.pixelSize * 1.1)
            wrapMode: Text.Wrap
        }
        PC.Label {
            id: cuerpo
            visible: text !== ""
            Layout.fillWidth: true
            text: raiz.texto
            color: raiz.colorTexto
            wrapMode: Text.Wrap
        }
    }
}
