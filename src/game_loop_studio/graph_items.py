from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QFontMetricsF, QPainter, QPainterPath, QPainterPathStroker, QPen

from .theme import T,route_color
from PySide6.QtWidgets import (QGraphicsEllipseItem,QGraphicsItem,QGraphicsPathItem,
                               QGraphicsRectItem,QGraphicsSimpleTextItem,QGraphicsView)

KINDS = {"script":"本地脚本","agent":"模型工人","human_gate":"人工签收","terminal":"终点"}
KIND_TONES = {"script":"gray","agent":"info","human_gate":"warn","terminal":"ok"}
ROUTES = {"PASS":"通过","REWORK":"返修"}
WIDTH,HEIGHT = 228,88


def caption(parent,text,x,y,size,color="",bold=False,width=None):
    item = QGraphicsSimpleTextItem(parent)
    font = item.font()
    font.setPointSize(size)
    font.setBold(bold)
    item.setFont(font)
    item.setText(QFontMetricsF(font).elidedText(text,Qt.TextElideMode.ElideRight,width) if width else text)
    item.setPos(x,y)
    if color:
        item.setBrush(QColor(color))
    item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
    return item


class Port(QGraphicsEllipseItem):
    def __init__(self,node,route,x,y):
        super().__init__(-7,-7,14,14,node)
        self.editor,self.sid,self.route = node.editor,node.stage["id"],route
        self.setPos(x,y)
        self.setBrush(QColor(route_color(route)))
        self.setPen(QPen(QColor(T["node"]),1.5))
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.refresh()
        self.dragged = False

    def refresh(self):
        connected=bool(self.parentItem().stage.get("transitions",{}).get(self.route))
        self.setBrush(QColor(route_color(self.route) if connected else T["node"]))
        self.setPen(QPen(QColor(T["node"] if connected else T["border_hover"]),1.5))
        self.setToolTip(ROUTES[self.route]+("出口" if connected else "未连线")+" · 点击后选目标，或拖到目标阶段")

    def mousePressEvent(self,event):
        self.dragged = False
        self.editor.begin_wire(self.sid,self.route)
        event.accept()

    def mouseMoveEvent(self,event):
        self.dragged |= (event.scenePos()-self.scenePos()).manhattanLength()>5
        self.editor.preview_wire(event.scenePos())
        event.accept()

    def mouseReleaseEvent(self,event):
        if self.dragged:
            for obj in self.scene().items(event.scenePos()):
                while obj and not isinstance(obj,Node):
                    obj=obj.parentItem()
                if obj:
                    self.editor.end_wire(obj.stage["id"])
                    break
            else:
                self.editor.cancel_wire()
        event.accept()


class Node(QGraphicsRectItem):
    def __init__(self,editor,stage):
        super().__init__(0,0,WIDTH,HEIGHT)
        self.editor,self.stage = editor,stage
        self.setBrush(QColor(T["node"]))
        self.setPen(QPen(QColor(T["border2"]),1.2))
        self.hovered=False
        self.setAcceptHoverEvents(True)
        flags=QGraphicsItem.GraphicsItemFlag
        self.setFlags(flags.ItemIsMovable|flags.ItemIsSelectable|flags.ItemSendsGeometryChanges)
        self.title=caption(self,stage["name"],18,10,11,T["text"],True,WIDTH-30)
        self.assignment=caption(self,editor.stage_assignment(stage),18,36,9,T["muted"],width=WIDTH-30)
        self.setToolTip(stage["name"]+" · "+stage["id"]+"\n"+editor.stage_assignment(stage))
        self.ports={}
        if stage["kind"]!="terminal":
            for route,x,y in (("PASS",WIDTH/2,HEIGHT),("REWORK",WIDTH,HEIGHT-20)):
                self.ports[route]=Port(self,route,x,y)
                caption(self,ROUTES[route],x-37 if route=="REWORK" else x-13,y-9 if route=="REWORK" else y-22,8,route_color(route))
        self.before=None

    def boundingRect(self):
        return super().boundingRect().adjusted(-4,-4,6,8)

    def paint(self,painter,option,widget=None):
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        box=QRectF(0,0,WIDTH,HEIGHT)
        painter.setPen(Qt.PenStyle.NoPen)
        for spread,alpha in ((5,10),(3,16),(1.5,22)):
            shade = QColor(0,0,0,int(alpha*(2.2 if T["dark"] else 1)))
            painter.setBrush(shade)
            painter.drawRoundedRect(box.adjusted(-spread/2,spread/2,spread/2,spread+1),11+spread/2,11+spread/2)
        selected=self.isSelected()
        painter.setBrush(QColor(T["node"]))
        edge=QColor(T["accent"]) if selected else QColor(T["border_hover"]) if self.hovered else QColor(T["border2"])
        painter.setPen(QPen(edge,2.2 if selected else 1.2))
        painter.drawRoundedRect(box,10,10)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(T[KIND_TONES.get(self.stage.get("kind"),"gray")]))
        painter.drawRoundedRect(QRectF(6,12,4,HEIGHT-24),2,2)

    def hoverEnterEvent(self,event):
        self.hovered=True
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self,event):
        self.hovered=False
        self.update()
        super().hoverLeaveEvent(event)

    def rename(self):
        self.title.setText(QFontMetricsF(self.title.font()).elidedText(self.stage["name"],Qt.TextElideMode.ElideRight,WIDTH-30))
        self.setToolTip(self.stage["name"]+" · "+self.stage["id"])

    def itemChange(self,change,value):
        if change==QGraphicsItem.GraphicsItemChange.ItemPositionChange:
            return self.editor.free_position(self,value)
        if change==QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged and not self.editor.loading:
            before=self.editor.snapshot() if self.before is None else None
            self.stage["ui"]={"x":int(value.x()),"y":int(value.y())}
            self.editor.redraw_edges()
            if before:
                self.editor.remember(before)
        return super().itemChange(change,value)

    def mousePressEvent(self,event):
        if self.editor.wiring:
            self.editor.end_wire(self.stage["id"])
            event.accept()
            return
        self.editor.select(self.stage["id"],reveal=False)
        self.before=self.editor.snapshot()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self,event):
        super().mouseReleaseEvent(event)
        if self.before:
            self.editor.remember(self.before)
            self.before=None


class Edge(QGraphicsPathItem):
    def __init__(self,editor,source,route,target,points):
        super().__init__(connection(points))
        self.editor,self.source,self.route=editor,source,route
        self.target,self.points=target,points
        self.setZValue(-1)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable)
        self.setPen(QPen(QColor(route_color(route)),2,Qt.PenStyle.SolidLine if route=="PASS" else Qt.PenStyle.DashLine))
        self.setToolTip(editor.nodes[source].stage["name"]+" → "+editor.nodes[target].stage["name"]+" · "+ROUTES[route])
        b=QPointF(*points[-1])
        arrow=QPainterPath(b)
        for dx,dy in (((-4,-8),(4,-8)) if route=="PASS" else ((8,-4),(8,4))):
            arrow.lineTo(b+QPointF(dx,dy))
        arrow.closeSubpath()
        head=QGraphicsPathItem(arrow,self)
        head.setBrush(QBrush(QColor(route_color(route))))
        head.setPen(QPen(Qt.PenStyle.NoPen))
        head.setAcceptedMouseButtons(Qt.MouseButton.NoButton)

    def shape(self):
        stroke=QPainterPathStroker()
        stroke.setWidth(13)
        return stroke.createStroke(self.path())

    def mousePressEvent(self,event):
        self.editor.select(self.source,reveal=False)
        super().mousePressEvent(event)
        self.scene().clearSelection()
        self.setSelected(True)


def connection(points):
    path=QPainterPath(QPointF(*points[0]))
    for point in points[1:]:
        path.lineTo(QPointF(*point))
    return path


class Canvas(QGraphicsView):
    def drawBackground(self,painter,rect):
        painter.fillRect(rect,QColor(T["canvas"]))
        step=24
        painter.setPen(QPen(QColor(T["canvas_dot"]),1.6))
        left,top=int(rect.left())-int(rect.left())%step,int(rect.top())-int(rect.top())%step
        points=[QPointF(x,y) for x in range(left,int(rect.right())+step,step) for y in range(top,int(rect.bottom())+step,step)]
        if len(points)<12000:
            painter.drawPoints(points)

    def wheelEvent(self,event):
        factor=1.15 if event.angleDelta().y()>0 else 1/1.15
        if 0.16<self.transform().m11()*factor<3:
            self.scale(factor,factor)
        event.accept()
