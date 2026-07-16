# -*- coding: utf-8 -*-
"""
범용 웹 크롤러 GUI
------------------
- 정적 사이트: requests + BeautifulSoup
- 동적(JS 렌더링) 사이트: Selenium (Chrome, headless)
- 컬럼(필드)마다 CSS 선택자 + 추출 속성(text/href/src/기타attr/html)을 지정하면
  해당 선택자에 매칭되는 요소들을 같은 순서로 묶어서(zip) 행(row)을 만듭니다.
- 페이지네이션: URL에 {page} 자리표시자를 넣고 시작/끝 번호를 지정하면 여러 페이지 순회
- 결과는 미리보기 테이블에 표시되고, CSV로 저장 가능

주의:
- robots.txt / 이용약관을 확인하고, 과도한 요청으로 서버에 부담을 주지 않도록
  요청 사이 지연(delay)을 적절히 설정하세요.
- Selenium 동적 모드는 로컬에 Chrome 브라우저가 설치되어 있어야 합니다.
  (Selenium 4.6+ 는 드라이버를 자동으로 관리합니다)
"""

import sys
import csv
import time
import traceback

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QFormLayout,
    QLineEdit, QPushButton, QRadioButton, QButtonGroup, QSpinBox, QCheckBox,
    QTableWidget, QTableWidgetItem, QTextEdit, QLabel, QFileDialog,
    QMessageBox, QGroupBox, QHeaderView, QDoubleSpinBox, QProgressBar
)

import requests
from bs4 import BeautifulSoup


# ---------------------------------------------------------------------------
# 크롤링 워커 (별도 스레드에서 실행 -> GUI 멈춤 방지)
# ---------------------------------------------------------------------------
class CrawlWorker(QThread):
    log = Signal(str)
    progress = Signal(int, int)          # (현재, 전체)
    row_ready = Signal(list)             # 한 행의 데이터
    finished_ok = Signal(int)            # 총 수집된 행 수
    failed = Signal(str)

    def __init__(self, config: dict):
        super().__init__()
        self.config = config
        self._stop_requested = False

    def stop(self):
        self._stop_requested = True

    # -- URL 목록 생성 (페이지네이션 처리) -----------------------------------
    def _build_urls(self):
        base_url = self.config["url"]
        if self.config["use_pagination"] and "{page}" in base_url:
            start, end = self.config["page_start"], self.config["page_end"]
            return [base_url.replace("{page}", str(p)) for p in range(start, end + 1)]
        return [base_url]

    # -- 정적 페이지 가져오기 --------------------------------------------
    def _fetch_static(self, url: str):
        headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/124.0 Safari/537.36")
        }
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
        resp.encoding = resp.apparent_encoding or resp.encoding
        return BeautifulSoup(resp.text, "html.parser")

    # -- 동적 페이지 가져오기 (Selenium) -----------------------------------
    def _get_driver(self):
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options

        options = Options()
        options.add_argument("--headless=new")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--window-size=1400,1000")
        options.add_argument(
            "user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        )
        # Selenium 4.6+ 는 Selenium Manager 가 드라이버를 자동으로 내려받습니다.
        driver = webdriver.Chrome(options=options)
        return driver

    def _fetch_dynamic_html(self, driver, url: str, wait_sec: float):
        driver.get(url)
        if wait_sec > 0:
            time.sleep(wait_sec)
        return BeautifulSoup(driver.page_source, "html.parser")

    # -- 한 페이지(soup)에서 필드 추출 ---------------------------------------
    @staticmethod
    def _extract_value(el, attr: str):
        if attr == "text":
            return el.get_text(strip=True)
        if attr == "html":
            return str(el)
        # href, src, 혹은 임의의 attribute 이름
        val = el.get(attr)
        return val if val is not None else ""

    def _extract_rows_from_soup(self, soup, fields):
        # 필드별로 매칭되는 모든 요소 수집
        per_field_values = []
        max_len = 0
        for f in fields:
            selector = f["selector"]
            attr = f["attr"]
            try:
                elements = soup.select(selector)
            except Exception as e:
                self.log.emit(f"  [경고] 선택자 오류 '{selector}': {e}")
                elements = []
            values = [self._extract_value(el, attr) for el in elements]
            per_field_values.append(values)
            max_len = max(max_len, len(values))

        if max_len == 0:
            return []

        lengths = {len(v) for v in per_field_values}
        if len(lengths) > 1:
            self.log.emit(
                f"  [알림] 필드별 매칭 개수가 서로 다릅니다 {lengths} "
                f"-> 짧은 쪽은 빈 값으로 채웁니다."
            )

        rows = []
        for i in range(max_len):
            row = []
            for values in per_field_values:
                row.append(values[i] if i < len(values) else "")
            rows.append(row)
        return rows

    # -- 메인 실행 ----------------------------------------------------------
    def run(self):
        try:
            engine = self.config["engine"]          # "static" | "dynamic" | "auto"
            fields = self.config["fields"]
            delay = self.config["delay"]
            wait_sec = self.config["dynamic_wait"]

            urls = self._build_urls()
            total = len(urls)
            total_rows = 0

            driver = None
            try:
                for idx, url in enumerate(urls, start=1):
                    if self._stop_requested:
                        self.log.emit("사용자 요청으로 중단되었습니다.")
                        break

                    self.log.emit(f"[{idx}/{total}] 요청: {url}")
                    soup = None
                    used_engine = engine

                    if engine in ("static", "auto"):
                        try:
                            soup = self._fetch_static(url)
                        except Exception as e:
                            self.log.emit(f"  정적 요청 실패: {e}")
                            soup = None

                    rows = self._extract_rows_from_soup(soup, fields) if soup else []

                    if engine == "auto" and len(rows) == 0:
                        self.log.emit("  정적 방식으로 결과 없음 -> 동적(Selenium) 방식 시도")
                        used_engine = "dynamic"

                    if engine == "dynamic" or (engine == "auto" and used_engine == "dynamic"):
                        if driver is None:
                            self.log.emit("  Chrome 드라이버 초기화 중 (최초 1회, 시간이 걸릴 수 있음)...")
                            driver = self._get_driver()
                        soup = self._fetch_dynamic_html(driver, url, wait_sec)
                        rows = self._extract_rows_from_soup(soup, fields)

                    self.log.emit(f"  -> {len(rows)}개 행 수집")
                    for r in rows:
                        self.row_ready.emit(r)
                        total_rows += 1

                    self.progress.emit(idx, total)

                    if delay > 0 and idx < total:
                        time.sleep(delay)
            finally:
                if driver is not None:
                    driver.quit()

            self.finished_ok.emit(total_rows)

        except Exception:
            self.failed.emit(traceback.format_exc())


# ---------------------------------------------------------------------------
# 메인 윈도우
# ---------------------------------------------------------------------------
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("범용 웹 크롤러")
        self.resize(980, 780)
        self.worker = None
        self.result_rows = []  # 마지막 크롤링 결과 저장 (CSV 저장용)

        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)

        # --- URL / 페이지네이션 ---
        url_group = QGroupBox("대상 URL")
        url_layout = QFormLayout(url_group)
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText(
            "https://example.com/list?page={page}  (페이지네이션 사용 시 {page} 포함)"
        )
        url_layout.addRow("URL:", self.url_edit)

        page_row = QHBoxLayout()
        self.use_pagination_chk = QCheckBox("여러 페이지 순회 (URL에 {page} 필요)")
        self.page_start_spin = QSpinBox()
        self.page_start_spin.setRange(1, 100000)
        self.page_start_spin.setValue(1)
        self.page_end_spin = QSpinBox()
        self.page_end_spin.setRange(1, 100000)
        self.page_end_spin.setValue(1)
        page_row.addWidget(self.use_pagination_chk)
        page_row.addWidget(QLabel("시작:"))
        page_row.addWidget(self.page_start_spin)
        page_row.addWidget(QLabel("끝:"))
        page_row.addWidget(self.page_end_spin)
        page_row.addStretch()
        url_layout.addRow(page_row)

        main_layout.addWidget(url_group)

        # --- 엔진 선택 ---
        engine_group = QGroupBox("크롤링 엔진")
        engine_layout = QHBoxLayout(engine_group)
        self.radio_auto = QRadioButton("자동 (정적 우선, 실패 시 동적으로 전환)")
        self.radio_static = QRadioButton("정적 (requests, 빠름)")
        self.radio_dynamic = QRadioButton("동적 (Selenium, JS 렌더링 페이지)")
        self.radio_auto.setChecked(True)
        self.engine_group_btn = QButtonGroup(self)
        for rb in (self.radio_auto, self.radio_static, self.radio_dynamic):
            self.engine_group_btn.addButton(rb)
            engine_layout.addWidget(rb)

        engine_layout.addWidget(QLabel("  동적 대기(초):"))
        self.dynamic_wait_spin = QDoubleSpinBox()
        self.dynamic_wait_spin.setRange(0, 30)
        self.dynamic_wait_spin.setSingleStep(0.5)
        self.dynamic_wait_spin.setValue(2.0)
        engine_layout.addWidget(self.dynamic_wait_spin)

        engine_layout.addWidget(QLabel("  요청 간 지연(초):"))
        self.delay_spin = QDoubleSpinBox()
        self.delay_spin.setRange(0, 60)
        self.delay_spin.setSingleStep(0.5)
        self.delay_spin.setValue(1.0)
        engine_layout.addWidget(self.delay_spin)

        main_layout.addWidget(engine_group)

        # --- 필드(컬럼) 정의 테이블 ---
        field_group = QGroupBox("추출 필드 (컬럼) 정의 - CSS 선택자 기준")
        field_layout = QVBoxLayout(field_group)

        self.field_table = QTableWidget(0, 3)
        self.field_table.setHorizontalHeaderLabels(["필드명(컬럼헤더)", "CSS 선택자", "속성(text/href/src/기타)"])
        self.field_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.field_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.field_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        field_layout.addWidget(self.field_table)

        field_btn_row = QHBoxLayout()
        add_field_btn = QPushButton("필드 추가")
        remove_field_btn = QPushButton("선택 필드 삭제")
        add_field_btn.clicked.connect(self.add_field_row)
        remove_field_btn.clicked.connect(self.remove_selected_field_row)
        field_btn_row.addWidget(add_field_btn)
        field_btn_row.addWidget(remove_field_btn)
        field_btn_row.addStretch()
        field_layout.addLayout(field_btn_row)

        hint = QLabel(
            "예) 뉴스 목록: 필드명=제목, 선택자='a.title', 속성=text  /  필드명=링크, 선택자='a.title', 속성=href\n"
            "각 필드의 선택자가 매칭하는 요소 개수가 같으면 같은 행으로 묶입니다."
        )
        hint.setStyleSheet("color: gray;")
        field_layout.addWidget(hint)

        main_layout.addWidget(field_group)

        # --- 실행 컨트롤 ---
        run_row = QHBoxLayout()
        self.run_btn = QPushButton("크롤링 시작")
        self.stop_btn = QPushButton("중단")
        self.stop_btn.setEnabled(False)
        self.save_csv_btn = QPushButton("CSV로 저장")
        self.run_btn.clicked.connect(self.start_crawl)
        self.stop_btn.clicked.connect(self.stop_crawl)
        self.save_csv_btn.clicked.connect(self.save_csv)
        run_row.addWidget(self.run_btn)
        run_row.addWidget(self.stop_btn)
        run_row.addWidget(self.save_csv_btn)
        run_row.addStretch()
        main_layout.addLayout(run_row)

        self.progress_bar = QProgressBar()
        main_layout.addWidget(self.progress_bar)

        # --- 로그 ---
        self.log_edit = QTextEdit()
        self.log_edit.setReadOnly(True)
        self.log_edit.setFixedHeight(120)
        main_layout.addWidget(self.log_edit)

        # --- 결과 미리보기 테이블 ---
        result_label = QLabel("결과 미리보기")
        main_layout.addWidget(result_label)
        self.result_table = QTableWidget(0, 0)
        main_layout.addWidget(self.result_table)

        # 기본 필드 2개 추가 (사용자 편의)
        self.add_field_row(default_name="제목", default_selector="", default_attr="text")
        self.add_field_row(default_name="링크", default_selector="", default_attr="href")

    # -- 필드 테이블 관리 -----------------------------------------------
    def add_field_row(self, default_name="", default_selector="", default_attr="text"):
        row = self.field_table.rowCount()
        self.field_table.insertRow(row)
        self.field_table.setItem(row, 0, QTableWidgetItem(default_name))
        self.field_table.setItem(row, 1, QTableWidgetItem(default_selector))
        self.field_table.setItem(row, 2, QTableWidgetItem(default_attr))

    def remove_selected_field_row(self):
        rows = sorted({idx.row() for idx in self.field_table.selectedIndexes()}, reverse=True)
        for r in rows:
            self.field_table.removeRow(r)

    def _collect_fields(self):
        fields = []
        for row in range(self.field_table.rowCount()):
            name_item = self.field_table.item(row, 0)
            sel_item = self.field_table.item(row, 1)
            attr_item = self.field_table.item(row, 2)
            name = name_item.text().strip() if name_item else ""
            selector = sel_item.text().strip() if sel_item else ""
            attr = attr_item.text().strip() if attr_item else "text"
            if not selector:
                continue
            fields.append({"name": name or f"field{row+1}", "selector": selector, "attr": attr or "text"})
        return fields

    # -- 실행/중단 ---------------------------------------------------------
    def start_crawl(self):
        url = self.url_edit.text().strip()
        if not url:
            QMessageBox.warning(self, "입력 필요", "URL을 입력하세요.")
            return

        fields = self._collect_fields()
        if not fields:
            QMessageBox.warning(self, "입력 필요", "최소 1개 이상의 필드(CSS 선택자)를 입력하세요.")
            return

        if self.radio_auto.isChecked():
            engine = "auto"
        elif self.radio_static.isChecked():
            engine = "static"
        else:
            engine = "dynamic"

        config = {
            "url": url,
            "use_pagination": self.use_pagination_chk.isChecked(),
            "page_start": self.page_start_spin.value(),
            "page_end": self.page_end_spin.value(),
            "engine": engine,
            "dynamic_wait": self.dynamic_wait_spin.value(),
            "delay": self.delay_spin.value(),
            "fields": fields,
        }

        # 결과 테이블 초기화
        self.result_rows = []
        headers = [f["name"] for f in fields]
        self.result_table.setColumnCount(len(headers))
        self.result_table.setHorizontalHeaderLabels(headers)
        self.result_table.setRowCount(0)
        self.log_edit.clear()
        self.progress_bar.setValue(0)

        self.worker = CrawlWorker(config)
        self.worker.log.connect(self.on_log)
        self.worker.progress.connect(self.on_progress)
        self.worker.row_ready.connect(self.on_row_ready)
        self.worker.finished_ok.connect(self.on_finished)
        self.worker.failed.connect(self.on_failed)
        self.worker.start()

        self.run_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)

    def stop_crawl(self):
        if self.worker:
            self.worker.stop()
            self.on_log("중단 요청됨. 현재 페이지 처리 완료 후 정지합니다...")

    # -- 워커 신호 처리 ------------------------------------------------------
    def on_log(self, msg: str):
        self.log_edit.append(msg)

    def on_progress(self, current: int, total: int):
        pct = int(current / total * 100) if total else 0
        self.progress_bar.setValue(pct)

    def on_row_ready(self, row: list):
        self.result_rows.append(row)
        r = self.result_table.rowCount()
        self.result_table.insertRow(r)
        for c, val in enumerate(row):
            self.result_table.setItem(r, c, QTableWidgetItem(str(val)))

    def on_finished(self, total_rows: int):
        self.run_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.on_log(f"완료. 총 {total_rows}개 행 수집됨.")
        self.progress_bar.setValue(100)

    def on_failed(self, err: str):
        self.run_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.on_log("오류 발생:\n" + err)
        QMessageBox.critical(self, "오류", "크롤링 중 오류가 발생했습니다. 로그를 확인하세요.")

    # -- CSV 저장 -----------------------------------------------------------
    def save_csv(self):
        if not self.result_rows:
            QMessageBox.information(self, "저장할 데이터 없음", "먼저 크롤링을 실행하세요.")
            return
        path, _ = QFileDialog.getSaveFileName(self, "CSV로 저장", "crawl_result.csv", "CSV Files (*.csv)")
        if not path:
            return
        headers = [self.result_table.horizontalHeaderItem(c).text()
                   for c in range(self.result_table.columnCount())]
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f)
                writer.writerow(headers)
                writer.writerows(self.result_rows)
            QMessageBox.information(self, "저장 완료", f"저장되었습니다:\n{path}")
        except Exception as e:
            QMessageBox.critical(self, "저장 실패", str(e))


def main():
    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
