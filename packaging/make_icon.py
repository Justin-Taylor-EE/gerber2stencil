"""Draw the app icon (a grey stencil with pad openings) and save it as packaging/icon.ico."""
from pathlib import Path

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter

app = QGuiApplication([])
size = 256
img = QImage(size, size, QImage.Format_ARGB32)
img.fill(Qt.transparent)
p = QPainter(img)
p.setRenderHint(QPainter.Antialiasing)
p.setPen(Qt.NoPen)
p.setBrush(QColor("#1f6f3a"))
p.drawRoundedRect(QRectF(8, 8, 240, 240), 36, 36)          # PCB
p.setBrush(QColor("#d9d9d9"))
p.drawRoundedRect(QRectF(28, 28, 200, 200), 22, 22)        # stencil sheet
p.setBrush(QColor("#2b2d31"))
for x, y, w, h in [(60, 60, 22, 40), (100, 60, 22, 40), (150, 66, 50, 26),
                   (60, 130, 140, 12), (60, 154, 140, 12), (60, 180, 28, 22), (172, 180, 28, 22)]:
    p.drawRoundedRect(QRectF(x, y, w, h), 3, 3)            # pad openings
p.end()
out = Path(__file__).with_name("icon.ico")
assert img.save(str(out)), "ICO writer missing"
print(out)
