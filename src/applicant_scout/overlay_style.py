"""Qt stylesheet shared by the overlay and its controls."""

STYLESHEET = """
#rootContainer {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 0, y2: 1,
        stop: 0 rgba(16, 18, 25, 246),
        stop: 0.58 rgba(10, 12, 17, 246),
        stop: 1 rgba(6, 7, 11, 246)
    );
    border: 1px solid rgba(127, 99, 58, 230);
    border-radius: 7px;
}
#titleBar {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 0, y2: 1,
        stop: 0 rgba(40, 38, 36, 248),
        stop: 0.45 rgba(27, 27, 31, 248),
        stop: 1 rgba(16, 18, 24, 248)
    );
    border-bottom: 1px solid rgba(120, 91, 52, 205);
    border-top-left-radius: 7px;
    border-top-right-radius: 7px;
}
#titleLabel {
    color: #f0e8d7;
    font-size: 12px;
    font-weight: 600;
    padding: 3px 4px;
}
#settingsButton,
#hideButton {
    background-color: rgba(20, 22, 29, 130);
    color: #d9c8a7;
    border: 1px solid transparent;
    border-radius: 4px;
    font-size: 15px;
    font-weight: bold;
}
#settingsButton:hover,
#hideButton:hover {
    background-color: rgba(73, 62, 48, 215);
    color: #fff3d5;
    border-color: rgba(185, 145, 83, 190);
}
#settingsButton:pressed,
#hideButton:pressed {
    background-color: rgba(105, 72, 45, 235);
    border-color: #d7ad68;
}
#settingsButton:focus,
#hideButton:focus,
#sourceTabBar QPushButton:focus,
#roleFilterBar QPushButton:focus,
#infoDetailTabs QPushButton:focus,
#infoUnpinButton:focus,
#infoWclRetryButton:focus {
    border: 2px solid #e5cc80;
    border-radius: 4px;
}
#sourceTabBar {
    background-color: rgba(13, 15, 21, 218);
    border-bottom: 1px solid rgba(67, 56, 43, 185);
}
/* Tab padding clips the signs on the smaller nested key buttons. */
#sourceTabBar > QPushButton {
    color: #bdb9b2;
    background-color: rgba(31, 34, 43, 205);
    border: 1px solid rgba(82, 80, 78, 175);
    border-radius: 4px;
    padding: 2px 10px;
    font-size: 11px;
    font-weight: 600;
}
#sourceTabBar QPushButton:hover {
    color: #f2eadc;
    background-color: rgba(55, 55, 61, 225);
    border-color: rgba(145, 122, 85, 195);
}
#sourceTabBar QPushButton:checked {
    color: #fff5e8;
    background: qlineargradient(
        x1: 0, y1: 0, x2: 0, y2: 1,
        stop: 0 rgba(139, 79, 55, 245),
        stop: 1 rgba(83, 46, 36, 245)
    );
    border-color: rgba(218, 137, 95, 235);
}
#sourceTabBar QPushButton:pressed {
    background-color: rgba(111, 61, 43, 245);
    border-color: #edb47d;
}
#statusRow {
    background-color: rgba(11, 13, 18, 235);
    border-top: 1px solid rgba(75, 62, 46, 150);
}
#quotaChip,
#authChip,
#freshnessChip {
    color: #aaa9aa;
    background-color: rgba(32, 35, 44, 218);
    border: 1px solid rgba(78, 76, 73, 175);
    border-radius: 6px;
    font-size: 10px;
    padding: 1px 7px;
}
#quotaChip[statusState="active"],
#authChip[statusState="active"],
#freshnessChip[statusState="active"] {
    color: #c4ddf1;
    background-color: rgba(31, 57, 77, 220);
    border-color: rgba(76, 124, 157, 195);
}
#quotaChip[statusState="warning"],
#authChip[statusState="warning"],
#freshnessChip[statusState="warning"] {
    color: #f2daa5;
    background-color: rgba(78, 60, 29, 220);
    border-color: rgba(170, 132, 61, 205);
}
#quotaChip[statusState="critical"],
#authChip[statusState="critical"],
#freshnessChip[statusState="critical"] {
    color: #f3b6b0;
    background-color: rgba(82, 35, 39, 225);
    border-color: rgba(171, 72, 79, 205);
}
#overlayLauncher {
    background: qradialgradient(
        cx: 0.45, cy: 0.35, radius: 0.9,
        fx: 0.45, fy: 0.35,
        stop: 0 rgba(55, 48, 42, 248),
        stop: 0.55 rgba(25, 26, 32, 248),
        stop: 1 rgba(10, 11, 16, 248)
    );
    border: 2px solid rgba(199, 151, 83, 235);
    border-radius: 11px;
    color: #f0c77c;
    font-size: 14px;
    font-weight: bold;
}
#overlayLauncher:hover {
    color: #fff2c8;
    border-color: #e5c077;
    background-color: rgba(62, 52, 43, 248);
}
#overlayLauncher:pressed {
    color: #ffffff;
    background-color: rgba(111, 65, 44, 250);
    border-color: #f0bd7d;
}
#overlayLauncher:focus {
    border: 2px solid #e5cc80;
}
#targetKeyLabel {
    color: #d9bb78;
    font-size: 11px;
    font-weight: bold;
}
#targetKeyControl {
    background-color: rgba(24, 27, 35, 235);
    border: 1px solid rgba(188, 119, 79, 220);
    border-radius: 4px;
}
#targetKeySpin {
    color: #fff7e8;
    background-color: transparent;
    font-weight: bold;
}
#targetKeyControl[keyFocused="true"] {
    border-color: #e5cc80;
}
#targetKeyStepUp, #targetKeyStepDown {
    color: #e8ded0;
    background-color: rgba(48, 48, 56, 235);
    border: none;
    border-left: 1px solid rgba(115, 96, 73, 175);
    font-size: 12px;
    font-weight: bold;
    padding: 0;
}
#targetKeyStepUp {
    border-top-right-radius: 0;
    border-bottom-right-radius: 0;
}
#targetKeyStepDown {
    border-left-color: rgba(88, 77, 65, 190);
    border-top-right-radius: 2px;
    border-bottom-right-radius: 2px;
}
#targetKeyStepUp:hover, #targetKeyStepDown:hover {
    color: #ffffff;
    background-color: rgba(132, 77, 53, 225);
}
#targetKeyStepUp:focus, #targetKeyStepDown:focus {
    border: 2px solid #e5cc80;
}
#targetKeyStepUp:pressed, #targetKeyStepDown:pressed {
    background-color: rgba(165, 91, 59, 245);
}
/* Hover/pin info panel — opaque QWidget scout card. */
#infoPanel {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 1, y2: 1,
        stop: 0 rgba(18, 20, 27, 252),
        stop: 0.65 rgba(11, 13, 19, 252),
        stop: 1 rgba(18, 16, 17, 252)
    );
    border: 1px solid rgba(102, 84, 61, 215);
    border-radius: 6px;
}
#infoPanel QLabel {
    background-color: transparent;
    font-family: 'Segoe UI', 'Cantarell', 'Helvetica Neue', sans-serif;
}
#infoName {
    color: #f3ede1;
    font-size: 16px;
    font-weight: bold;
}
#infoRealm, #infoMeta, #infoDungeonKey {
    color: #99979a;
    font-size: 11px;
}
#infoPanelStatus {
    color: #9b999c;
    font-size: 12px;
    padding-top: 2px;
}
#infoPanelStateCard {
    background-color: rgba(27, 29, 37, 185);
    border: 1px solid rgba(91, 80, 66, 180);
    border-radius: 5px;
}
#infoPanelStateIcon {
    color: #b9a67e;
    font-size: 18px;
    font-weight: 600;
}
#infoPanelStateText {
    color: #b8b4ad;
    font-size: 12px;
}
#infoUnpinButton {
    color: #ddd3c2;
    background-color: rgba(38, 40, 48, 225);
    border: 1px solid rgba(103, 91, 74, 215);
    border-radius: 4px;
    font-size: 15px;
    font-weight: bold;
    padding-bottom: 2px;
}
#infoUnpinButton:hover {
    color: #fff6e6;
    background-color: rgba(72, 63, 51, 235);
    border-color: rgba(185, 145, 83, 220);
}
#infoUnpinButton:pressed {
    background-color: rgba(102, 71, 48, 245);
}
#infoWclRetryButton {
    color: #ffe8d8;
    background-color: rgba(82, 44, 35, 225);
    border: 1px solid rgba(205, 117, 80, 225);
    border-radius: 4px;
    font-size: 11px;
    font-weight: bold;
    padding: 1px 7px;
}
#infoWclRetryButton:hover {
    background-color: rgba(121, 62, 45, 240);
    border-color: #e69a72;
}
#infoWclRetryButton:pressed {
    background-color: rgba(151, 72, 48, 250);
}
#infoDetailTabs QPushButton {
    color: #bbb8b2;
    background-color: rgba(31, 34, 42, 195);
    border: 1px solid rgba(80, 77, 73, 175);
    border-radius: 4px;
    padding: 2px 8px;
    font-weight: bold;
    font-size: 11px;
}
#infoDetailTabs QPushButton:hover {
    color: #f2eadc;
    background-color: rgba(55, 54, 57, 220);
    border-color: rgba(145, 122, 85, 190);
}
#infoDetailTabs QPushButton:checked {
    background-color: rgba(132, 73, 51, 240);
    color: #fff7ed;
    border-color: rgba(222, 139, 96, 235);
}
#infoDetailTabs QPushButton:pressed {
    background-color: rgba(160, 84, 55, 245);
}
#infoDungeonName {
    color: #d8d2c8;
    font-size: 11px;
}
#infoDungeonMetric {
    font-size: 11px;
}
/* Role filter bar — toggle buttons checked-state lights up in the role
   colour for at-a-glance "what's filtered" reading. Per-role :checked
   selectors via objectName for distinct active colours. */
#roleFilterBar {
    background-color: rgba(14, 16, 22, 218);
    border-bottom: 1px solid rgba(68, 58, 46, 175);
}
#roleFilterBar QPushButton {
    color: #c5c2bd;
    background-color: rgba(31, 34, 42, 205);
    border: 1px solid rgba(80, 78, 75, 175);
    border-radius: 4px;
    padding: 2px 8px;
    font-weight: bold;
    font-size: 12px;
}
#roleFilterBar QPushButton:hover {
    color: #f4ede0;
    background-color: rgba(54, 55, 62, 225);
    border-color: rgba(139, 119, 86, 195);
}
#roleFilterBar QPushButton:pressed {
    background-color: rgba(76, 65, 52, 235);
}
#roleFilterBar QPushButton#roleBtn_DAMAGER:checked {
    background-color: #9f3f42;
    color: #ffffff;
    border-color: #d76668;
}
#roleFilterBar QPushButton#roleBtn_HEALER:checked {
    background-color: #287d49;
    color: #ffffff;
    border-color: #54b979;
}
#roleFilterBar QPushButton#roleBtn_TANK:checked {
    background-color: #315f99;
    color: #ffffff;
    border-color: #6497d0;
}
#roleFilterBar QPushButton#roleFilterReset {
    padding: 0 6px;
    font-size: 11px;
    color: #bbb6ad;
    background-color: rgba(44, 45, 51, 210);
    border-color: rgba(100, 91, 79, 190);
}
#roleFilterBar QPushButton#roleFilterReset:hover {
    color: #fff5e7;
    background-color: rgba(80, 68, 53, 235);
}
#roleFilterStatus {
    color: #8f8d8a;
    font-size: 11px;
}
QTableWidget {
    background-color: transparent;
    alternate-background-color: rgba(255, 245, 224, 7);
    color: #dfddd9;
    gridline-color: transparent;
    selection-background-color: transparent;
    border: none;
    font-size: 11px;
}
QTableWidget:focus {
    border: 2px solid #e5cc80;
}
QTableWidget::item {
    padding: 1px 3px;
}
QHeaderView::section {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 0, y2: 1,
        stop: 0 rgba(39, 40, 46, 248),
        stop: 1 rgba(23, 25, 31, 248)
    );
    color: #c2bdb4;
    padding: 3px 2px;
    border: none;
    border-right: 1px solid rgba(83, 75, 63, 120);
    border-bottom: 1px solid rgba(103, 84, 59, 185);
    font-size: 10px;
    font-weight: 600;
}
QHeaderView::section:hover {
    color: #f2e9d8;
    background-color: rgba(58, 56, 55, 250);
}
QScrollBar:vertical {
    background-color: rgba(9, 11, 16, 240);
    width: 10px;
    margin: 1px 0;
    border-left: 1px solid rgba(74, 64, 51, 125);
}
QScrollBar::handle:vertical {
    background-color: rgba(105, 91, 72, 220);
    min-height: 28px;
    border: 1px solid rgba(153, 123, 78, 190);
    border-radius: 4px;
}
QScrollBar::handle:vertical:hover {
    background-color: rgba(142, 116, 79, 235);
    border-color: rgba(202, 158, 92, 220);
}
QScrollBar:horizontal {
    background-color: rgba(9, 11, 16, 240);
    height: 10px;
    margin: 0 1px;
    border-top: 1px solid rgba(74, 64, 51, 125);
}
QScrollBar::handle:horizontal {
    background-color: rgba(105, 91, 72, 220);
    min-width: 28px;
    border: 1px solid rgba(153, 123, 78, 190);
    border-radius: 4px;
}
QScrollBar::handle:horizontal:hover {
    background-color: rgba(142, 116, 79, 235);
    border-color: rgba(202, 158, 92, 220);
}
QScrollBar::add-line,
QScrollBar::sub-line {
    width: 0;
    height: 0;
    background: none;
    border: none;
}
QScrollBar::add-page,
QScrollBar::sub-page {
    background: none;
}
/* Explicit QToolTip styling so tooltips render reliably on this overlay. */
/* WHY: Qt.Tool + WA_TranslucentBackground + WindowStaysOnTopHint hits a Qt-on-Windows */
/* corner where the default platform tooltip widget paints with a transparent backing */
/* and becomes invisible (the text is set, but the user never sees it). Forcing an */
/* explicit background + opaque colours via QSS makes Qt route the tooltip through */
/* the styled-widget path, which paints reliably. */
QToolTip {
    background-color: #15171d;
    color: #eee8dd;
    border: 1px solid #8b7049;
    border-radius: 4px;
    padding: 7px;
    font-size: 11px;
    max-width: 400px;
    /* opacity must be 255 — translucency on tooltip in this overlay setup hides it */
    opacity: 255;
}
"""
