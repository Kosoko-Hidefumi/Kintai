"""
職場勤怠管理・掲示板アプリ
Streamlitを使用した職員5名向けの勤怠管理と情報共有アプリケーション
"""
import ssl_bootstrap  # noqa: F401  # Google API 接続前に SSL 証明書を初期化

import streamlit as st
import pandas as pd
from datetime import datetime, date, timedelta
import uuid
import html
import re
from streamlit_calendar import calendar
import jpholiday
from database import (
    read_attendance_logs,
    write_attendance_log,
    read_overtime_logs,
    write_overtime_log,
    update_overtime_log,
    delete_overtime_log,
    read_bulletin_board,
    write_bulletin_post,
    delete_bulletin_post,
    update_bulletin_post,
    read_events,
    write_event,
    delete_all_attendance_logs,
    delete_all_events,
    delete_all_bulletin_posts,
    delete_attendance_log,
    update_attendance_logs,
    delete_event,
    update_event,
    read_staff,
    write_staff,
    delete_staff,
    update_staff
)
from utils import (
    calculate_fiscal_year,
    calculate_duration_hours,
    calculate_day_equivalent,
    calculate_compensatory_balance,
    compensatory_days_to_hours,
    COMPENSATORY_LEAVE_EFFECTIVE_DATE,
    build_staff_full_day_leave_dates_from_logs,
    japanese_business_calendar_dates_in_month,
)
from auth_cookie import (
    save_login_cookie,
    restore_login_from_cookie,
    clear_login_cookie,
    process_pending_cookie_ops,
)

# ページ設定（メニュー項目を消してソース・ヘルプ導線を減らす）
st.set_page_config(
    page_title="ハワイ大学システム",
    page_icon="📅",
    layout="wide",
    initial_sidebar_state="expanded",
    menu_items={
        "Get Help": None,
        "Report a bug": None,
        "About": None,
    },
)

# 右上ツールバー・デプロイ・フッター等を非表示（Streamlit Cloud 含む）
# ※リポジトリが GitHub 公開の場合、URL からコードは依然参照可能です。非公開リポジトリ推奨。
st.markdown(
    """
    <style>
        #MainMenu {visibility: hidden !important; height: 0 !important;}
        footer {visibility: hidden !important; height: 0 !important;}
        header[data-testid="stHeader"] {background: transparent !important;}
        [data-testid="stToolbar"] {display: none !important;}
        [data-testid="stDecoration"] {display: none !important;}
        .stDeployButton {display: none !important;}
        div[data-testid="stToolbarActions"] {display: none !important;}
        header a[href*="github.com"] {display: none !important;}
    </style>
    """,
    unsafe_allow_html=True,
)

# 定数定義
LEAVE_TYPES = ["年休", "夏休み", "代休", "病休", "盆休", "忌引き", "その他"]
ADMIN_USER = "管理者"

# 午前は職専免（記録・集計対象外）、午後を休暇4時間で消化する事由
EXEMPT_REASONS = {
    "人間ドック": {"hours": 4.0},
    "健康診断":   {"hours": 4.0},
}

# 上記事由で午後に充当できる休暇種別
EXEMPT_AFTERNOON_TYPES = ["年休", "代休", "夏休み"]

# 申請フォームの選択肢（EXEMPT_REASONS は type として保存されない）
APPLICATION_TYPES = ["年休", "夏休み", "代休", "人間ドック", "健康診断", "病休", "盆休", "忌引き", "その他"]

# 氏名に含まれる場合、代休の開始日制限・残高チェックを行わない（例：契約・任用区分により別管理）
COMPENSATORY_UNRESTRICTED_NAME_MARKER = "小底"

SPECIAL_HOLIDAY_EVENT_TYPE = "special_holiday"
SPECIAL_HOLIDAY_DEFAULT_COLOR = "#FF9800"


def _expand_date_range_to_dates(start: date, end: date) -> set[date]:
    """開始日〜終了日（両端含む）を日付集合に展開する。"""
    if end < start:
        start, end = end, start
    out: set[date] = set()
    cur = start
    while cur <= end:
        out.add(cur)
        cur += timedelta(days=1)
    return out


def _is_weekday(d: date) -> bool:
    """土日以外の平日かどうか（月=0 … 金=4）。"""
    return d.weekday() < 5


def time_select(label: str, default: str | object, key: str | None = None):
    """30分刻み（08:30〜20:00）のドロップダウンで時刻を選ばせ、datetime.time を返す。

    default は "HH:MM" 文字列または datetime.time。選択肢にない時刻（例：09:15）は
    丸めずにそのまま選択肢へ追加し、初期値として表示する。
    """
    default_str = default if isinstance(default, str) else default.strftime("%H:%M")
    options: list[str] = []
    cur = datetime.strptime("08:30", "%H:%M")
    last = datetime.strptime("20:00", "%H:%M")
    while cur <= last:
        options.append(cur.strftime("%H:%M"))
        cur += timedelta(minutes=30)
    if default_str not in options:
        options = sorted(options + [default_str])
    selected = st.selectbox(label, options=options, index=options.index(default_str), key=key)
    return datetime.strptime(selected, "%H:%M").time()


def _weekdays_in_date_range(start: date, end: date) -> list[date]:
    """開始日〜終了日のうち平日のみを昇順で返す。"""
    if end < start:
        start, end = end, start
    out: list[date] = []
    cur = start
    while cur <= end:
        if _is_weekday(cur):
            out.append(cur)
        cur += timedelta(days=1)
    return out


def _split_date_range_weekday_segments(start: date, end: date) -> list[tuple[date, date]]:
    """
    期間を平日のみの連続セグメントに分割する（土日で区切る）。
    例: 金〜月 → [(金, 金), (月, 月)]
    """
    if end < start:
        start, end = end, start
    segments: list[tuple[date, date]] = []
    seg_start: date | None = None
    cur = start
    while cur <= end:
        if _is_weekday(cur):
            if seg_start is None:
                seg_start = cur
        elif seg_start is not None:
            segments.append((seg_start, cur - timedelta(days=1)))
            seg_start = None
        cur += timedelta(days=1)
    if seg_start is not None:
        segments.append((seg_start, end))
    return segments

def _build_special_holiday_dates_from_events(df_events) -> frozenset[date]:
    """events シートの特休日（event_type=special_holiday）を日付集合にまとめる。"""
    if df_events is None or getattr(df_events, "empty", True):
        return frozenset()
    if "event_type" not in df_events.columns:
        return frozenset()

    dates: set[date] = set()
    for _, row in df_events.iterrows():
        if str(row.get("event_type", "")).strip() != SPECIAL_HOLIDAY_EVENT_TYPE:
            continue
        start_raw = row.get("start_date", "")
        end_raw = row.get("end_date", "") or start_raw
        try:
            start_d = pd.to_datetime(start_raw).date()
            end_d = pd.to_datetime(end_raw).date()
        except Exception:
            continue
        dates |= _expand_date_range_to_dates(start_d, end_d)
    return frozenset(dates)


def _count_presumed_attendance_days_in_month(
    year: int,
    month: int,
    full_day_leave_dates: set[date],
    special_holiday_dates: set[date],
) -> int:
    """営業日から終日休暇と特休日を除いた出勤可能日数。"""
    workdays = japanese_business_calendar_dates_in_month(year, month)
    excluded = set(full_day_leave_dates) | set(special_holiday_dates)
    return len(workdays - excluded)


# 休暇種別ごとに1列（年休／夏休み／代休／病休／盆休／忌引き／その他）
STAFF_MONTHLY_LEAVE_COLUMNS = {t: [t] for t in LEAVE_TYPES}
# LEAVE_TYPES にない種別（過去の種別・空欄など）は「その他」の列に入れる
STAFF_MONTHLY_OTHER_LEAVE_COLUMN = "その他"
STAFF_MONTHLY_VALUE_COLUMNS = ["勤務日数"] + list(STAFF_MONTHLY_LEAVE_COLUMNS)


def build_staff_monthly_summary(
    df_logs,
    year: int,
    staff_list: list,
    full_day_leave_by_staff: dict,
    special_holiday_dates: set[date],
) -> pd.DataFrame:
    """暦年 year の「職員×月」ごとの勤務日数と休暇取得日数の集計表を返す。

    1行＝職員×月（staff_list の順、1〜12月）。列は 職員名／月／勤務日数＋休暇種別（LEAVE_TYPES）ごとの列。
    休暇の列は attendance_logs の duration_hours の合計（時間）。duration_hours が
    数値化できない行は day_equivalent×8 時間で補い、どちらも不可なら 0 とする。
    """
    type_to_col = {t: col for col, types in STAFF_MONTHLY_LEAVE_COLUMNS.items() for t in types}
    leave_totals: dict[tuple[str, int, str], float] = {}

    required = {"date", "staff_name", "type"}
    if df_logs is not None and not getattr(df_logs, "empty", True) and required <= set(df_logs.columns):
        def _numeric_col(name: str) -> pd.Series:
            if name not in df_logs.columns:
                return pd.Series(float("nan"), index=df_logs.index)
            return pd.to_numeric(df_logs[name], errors="coerce")

        hours = _numeric_col("duration_hours")
        hours = hours.fillna(_numeric_col("day_equivalent") * 8.0).fillna(0.0)
        work = pd.DataFrame(
            {
                "staff": df_logs["staff_name"].astype(str).str.strip(),
                "dt": pd.to_datetime(df_logs["date"], errors="coerce"),
                "col": df_logs["type"].astype(str).str.strip().map(type_to_col).fillna(
                    STAFF_MONTHLY_OTHER_LEAVE_COLUMN
                ),
                "days": hours,
            }
        )
        work = work[work["dt"].notna() & work["col"].notna()]
        work = work[work["dt"].dt.year == year]
        if not work.empty:
            grouped = work.groupby(["staff", work["dt"].dt.month, "col"])["days"].sum()
            leave_totals = {(s, int(m), c): float(v) for (s, m, c), v in grouped.items()}

    rows = []
    for staff in staff_list:
        staff_key = str(staff).strip()
        full_day_dates = full_day_leave_by_staff.get(staff_key, set())
        for m in range(1, 13):
            row = {
                "職員名": staff,
                "月": m,
                "勤務日数": _count_presumed_attendance_days_in_month(
                    year, m, full_day_dates, special_holiday_dates
                ),
            }
            for col in STAFF_MONTHLY_LEAVE_COLUMNS:
                row[col] = round(leave_totals.get((staff_key, m, col), 0.0), 2)
            rows.append(row)
    return pd.DataFrame(rows, columns=["職員名", "月"] + STAFF_MONTHLY_VALUE_COLUMNS)


def staff_has_unrestricted_compensatory_leave(staff_name: str) -> bool:
    """代休をシステム残高・適用日ルールの対象外とする職員か。"""
    return COMPENSATORY_UNRESTRICTED_NAME_MARKER in str(staff_name).strip()


CALENDAR_CLICK_SESSION_KEY = "calendar_last_clicked_event"


def _normalize_event_id(value) -> str:
    """カレンダー・DB 間で event_id を比較可能な文字列に正規化する。"""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    s = str(value).strip()
    if s.lower() in ("nan", "none", ""):
        return ""
    return s


def _extract_calendar_event_click(calendar_result) -> dict | None:
    """streamlit-calendar の eventClick 戻り値からイベント dict を取り出す。"""
    if not calendar_result or not isinstance(calendar_result, dict):
        return None
    if calendar_result.get("callback") == "eventClick":
        inner = calendar_result.get("eventClick") or {}
        return inner.get("event")
    if "eventClick" in calendar_result:
        inner = calendar_result["eventClick"]
        if isinstance(inner, dict) and "event" in inner:
            return inner["event"]
    return None


def _apply_calendar_selection_from_result(calendar_result) -> None:
    """カレンダークリック結果をセッションに反映する。"""
    clicked = _extract_calendar_event_click(calendar_result)
    if clicked:
        st.session_state[CALENDAR_CLICK_SESSION_KEY] = clicked


def _attendance_event_id_from_click(clicked_event: dict) -> str:
    props = clicked_event.get("extendedProps") or {}
    event_id = _normalize_event_id(props.get("event_id"))
    if not event_id:
        event_id = _normalize_event_id(clicked_event.get("id"))
    return event_id


def _can_edit_attendance_record(staff_name: str) -> bool:
    """休暇申請の編集・削除権限（管理者または本人）。"""
    staff_name = str(staff_name).strip()
    selected = str(st.session_state.get("selected_user", "")).strip()
    if st.session_state.get("admin_authenticated"):
        return True
    return selected == staff_name


def _check_compensatory_leave_allowed(
    spreadsheet_id: str,
    staff_name: str,
    leave_type: str,
    start_date: date,
    total_hours: float,
    exclude_event_ids: list[str] | None = None,
) -> tuple[bool, str]:
    """代休申請・更新の残高・適用日チェック。成功時 (True, '')、失敗時 (False, メッセージ)。"""
    if leave_type != "代休":
        return True, ""
    exempt = staff_has_unrestricted_compensatory_leave(staff_name)
    if exempt:
        return True, ""
    if start_date < COMPENSATORY_LEAVE_EFFECTIVE_DATE:
        return False, (
            f"❌ 「代休」は **{COMPENSATORY_LEAVE_EFFECTIVE_DATE.strftime('%Y年%m月%d日')}以降開始**の休暇のみ選択できます。"
            "それ以前の取得は「その他」と備考「代休」で申請してください。"
        )
    balance = calculate_compensatory_balance(
        spreadsheet_id,
        staff_name,
        exclude_event_ids=exclude_event_ids,
    )
    total_hours = round(float(total_hours), 2)
    if balance["balance_hours"] < total_hours:
        return False, (
            f"❌ 代休残高が不足しています。\n"
            f"- 残業積立：{balance['overtime_hours']:.2f} h\n"
            f"- 取得済み：{balance['comp_taken_hours']:.2f} h\n"
            f"- 残高：{balance['balance_hours']:.2f} h\n"
            f"- 申請時間：{total_hours:.2f} h"
        )
    return True, ""


def _clear_calendar_click_state(event_id: str | None = None) -> None:
    """カレンダー選択・編集モードのセッション状態をクリア。"""
    st.session_state.pop(CALENDAR_CLICK_SESSION_KEY, None)
    if event_id:
        st.session_state.pop(f"editing_calendar_attendance_{event_id}", None)
        st.session_state.pop(f"editing_calendar_event_{event_id}", None)


# 研修医一覧（Vercel 上の外部アプリ）
RESIDENT_LIST_URL = "https://list-of-residents.vercel.app/"

_DEFAULT_STAFF_NAMES = ["職員A", "職員B", "職員C", "職員D", "職員E"]


def _reset_auth_state() -> None:
    """職員・管理者の認証状態をクリアする。"""
    st.session_state.admin_authenticated = False
    st.session_state.staff_authenticated = False
    st.session_state.current_staff_id = None
    st.session_state.pop("_authenticated_user", None)
    clear_login_cookie()


def _mark_user_authenticated(
    user_name: str,
    *,
    is_admin: bool,
    staff_id: str | None = None,
    persist_cookie: bool = True,
) -> None:
    """ログイン成功時にセッション状態を一括更新する。"""
    st.session_state.selected_user = user_name
    st.session_state._authenticated_user = user_name
    if is_admin:
        st.session_state.admin_authenticated = True
        st.session_state.staff_authenticated = False
        st.session_state.current_staff_id = None
    else:
        st.session_state.staff_authenticated = True
        st.session_state.admin_authenticated = False
        st.session_state.current_staff_id = staff_id

    if persist_cookie:
        save_login_cookie(
            user_name,
            "admin" if is_admin else "staff",
            staff_id or "",
        )


def _on_sidebar_user_changed() -> None:
    """ユーザー切替時のみ認証をリセット（リスト取得失敗による誤リセットを防ぐ）。"""
    new_user = st.session_state.sidebar_user_select
    prev_user = st.session_state.get("_authenticated_user") or st.session_state.get("selected_user")
    st.session_state.selected_user = new_user
    if prev_user is not None and new_user != prev_user:
        _reset_auth_state()


def get_staff_list():
    """
    スプレッドシートから職員リストを取得
    データがない場合はデフォルトリストを返す（直前に取得できたリストがあればそれを優先）
    """
    spreadsheet_id = get_spreadsheet_id()
    cached = st.session_state.get("_cached_staff_list")
    if not spreadsheet_id:
        return cached if cached else list(_DEFAULT_STAFF_NAMES)
    
    try:
        df_staff = read_staff(spreadsheet_id)
        if df_staff.empty:
            return cached if cached else list(_DEFAULT_STAFF_NAMES)
        
        # name列から職員名のリストを取得
        staff_names = df_staff["name"].tolist()
        if staff_names:
            st.session_state["_cached_staff_list"] = staff_names
            return staff_names
        return cached if cached else list(_DEFAULT_STAFF_NAMES)
    except Exception:
        return cached if cached else list(_DEFAULT_STAFF_NAMES)


def style_compensatory_balance_table(df_balance: pd.DataFrame):
    """
    「残高日数」の負値セルを強調。
    pandas 2.2+ では Styler.applymap が廃止され map に統一されている。
    """
    def highlight_negative(v):
        return "background-color: #ffcccc" if isinstance(v, (int, float)) and v < 0 else ""

    subset = ["残高時間（h）"]
    styler = df_balance.style
    if hasattr(styler, "map"):
        return styler.map(highlight_negative, subset=subset)
    return styler.applymap(highlight_negative, subset=subset)


# セッション状態の初期化
if "selected_user" not in st.session_state:
    st.session_state.selected_user = None
if "admin_authenticated" not in st.session_state:
    st.session_state.admin_authenticated = False
if "staff_authenticated" not in st.session_state:
    st.session_state.staff_authenticated = False
if "current_staff_id" not in st.session_state:
    st.session_state.current_staff_id = None

process_pending_cookie_ops()

if not st.session_state.admin_authenticated and not st.session_state.staff_authenticated:
    _restored_login = restore_login_from_cookie()
    if _restored_login:
        _restored_user, _restored_role, _restored_staff_id = _restored_login
        _mark_user_authenticated(
            _restored_user,
            is_admin=_restored_role == "admin",
            staff_id=_restored_staff_id or None,
            persist_cookie=False,
        )


@st.cache_resource
def get_runtime_ui_flags():
    """全セッションで共有するUIフラグ。"""
    return {"hide_overtime_menu": False}


def is_overtime_menu_hidden() -> bool:
    return bool(get_runtime_ui_flags().get("hide_overtime_menu", False))


def set_overtime_menu_hidden(hidden: bool) -> None:
    get_runtime_ui_flags()["hide_overtime_menu"] = bool(hidden)

# スプレッドシートIDの初期化（デフォルト値の読み込み）
if "spreadsheet_id" not in st.session_state:
    default_id = ""
    try:
        # secrets.tomlからデフォルト値を読み込む
        if hasattr(st, 'secrets') and "spreadsheet_id" in st.secrets:
            default_id = st.secrets["spreadsheet_id"]
            st.session_state.spreadsheet_id = default_id
        else:
            st.session_state.spreadsheet_id = ""
    except Exception as e:
        # エラーが発生した場合は空文字
        st.session_state.spreadsheet_id = ""


def get_spreadsheet_id():
    """スプレッドシートIDを取得（セッション状態またはデフォルト値）"""
    # デフォルト値の取得
    default_id = ""
    try:
        # secrets.tomlファイルを直接読み込む
        import tomllib
        import os
        secrets_path = os.path.join(".streamlit", "secrets.toml")
        if os.path.exists(secrets_path):
            with open(secrets_path, "rb") as f:
                secrets_data = tomllib.load(f)
                # ルートレベルから取得を試す
                default_id = secrets_data.get("spreadsheet_id", "")
                # gcp_service_accountセクション内にもある場合（誤って配置された場合）
                if not default_id and "gcp_service_account" in secrets_data:
                    gcp_data = secrets_data["gcp_service_account"]
                    if isinstance(gcp_data, dict) and "spreadsheet_id" in gcp_data:
                        default_id = gcp_data["spreadsheet_id"]
    except Exception as e:
        # エラーが発生した場合も続行
        pass
    
    # セッション状態が空でデフォルト値がある場合、セッション状態を更新
    if not st.session_state.spreadsheet_id and default_id:
        st.session_state.spreadsheet_id = default_id
    
    result = st.session_state.spreadsheet_id or default_id
    return result


def queue_balloons_on_next_run():
    """次回の再描画時に風船演出を表示するフラグを立てる。"""
    st.session_state["_show_balloons_next_run"] = True


def render_queued_balloons():
    """前回処理で予約された風船演出を表示する。"""
    if st.session_state.pop("_show_balloons_next_run", False):
        st.balloons()


def _inject_streamlit_calendar_iframe_resize(min_height: int = 900) -> None:
    """streamlit-calendar の iframe 高さを内容に合わせて再計算（6週表示かつ行の無駄な余白を防ぐ）。"""
    st.components.v1.html(
        f"""
        <script>
        (function () {{
            const TITLE = "streamlit_calendar.calendar";
            const MIN = {min_height};
            function measureAndResize() {{
                try {{
                    const doc = window.parent.document;
                    const iframe = doc.querySelector('iframe[title="' + TITLE + '"]');
                    if (!iframe) return false;
                    // いったん十分な高さを確保してから実寸を計測（縮んだ iframe だと scrollHeight が過小になる）
                    iframe.style.height = "2400px";
                    const innerDoc = iframe.contentDocument || iframe.contentWindow.document;
                    if (!innerDoc || !innerDoc.body) return false;
                    let contentHeight = 0;
                    for (const sel of [".fc-view-harness", ".fc-scrollgrid", ".fc-daygrid-body", "body"]) {{
                        const el = innerDoc.querySelector(sel);
                        if (!el) continue;
                        contentHeight = Math.max(
                            contentHeight,
                            el.scrollHeight || 0,
                            el.offsetHeight || 0
                        );
                    }}
                    contentHeight = Math.max(
                        contentHeight,
                        innerDoc.body.scrollHeight || 0,
                        innerDoc.documentElement.scrollHeight || 0,
                        MIN
                    );
                    iframe.style.height = (contentHeight + 24) + "px";
                    iframe.style.minHeight = MIN + "px";
                    return true;
                }} catch (e) {{
                    return false;
                }}
            }}
            for (let i = 0; i < 24; i++) {{
                setTimeout(measureAndResize, i * 250);
            }}
        }})();
        </script>
        """,
        height=0,
    )


def show_calendar_page():
    """カレンダーページを表示"""
    st.header("🗓 カレンダー")
    
    spreadsheet_id = get_spreadsheet_id()
    if not spreadsheet_id:
        st.error("スプレッドシートIDが設定されていません。サイドバーで設定してください。")
        return
    
    # 休暇種別ごとの色設定
    leave_type_colors = {
        "年休": "#FF6B6B",      # 赤
        "夏休み": "#4ECDC4",    # 青緑
        "代休": "#9370DB",      # 紫
        "病休": "#95A5A6",      # グレー
        "盆休": "#FFA500",      # オレンジ
        "忌引き": "#696969",    # ディムグレー（弔事）
        "その他": "#87CEEB",    # 薄い青（スカイブルー）
        "人間ドック": "#F4A261",
        "健康診断": "#E9C46A",
    }
    
    # 勤怠ログを読み込む
    df_logs = read_attendance_logs(spreadsheet_id)
    
    # イベントデータを読み込む
    df_events = read_events(spreadsheet_id)
    
    if df_logs.empty and df_events.empty:
        st.info("まだ予定が登録されていません。")
        return
    
    # カレンダー用のイベントデータを作成
    calendar_events = []
    
    # 休暇ログを各日ごとに個別のイベントとして変換（グループ化しない）
    if not df_logs.empty:
        # 日付をdatetime型に変換
        df_logs["date"] = pd.to_datetime(df_logs["date"], errors="coerce")
        # 時系列順にソート（日付と時間を組み合わせて）
        def get_sort_datetime(row):
            """日付と時間を組み合わせてdatetimeオブジェクトを作成（ソート用）"""
            event_date = row.get("date")
            start_time = str(row.get("start_time", "")).strip()
            
            if pd.isna(event_date):
                return pd.NaT
            
            # start_timeが空の場合は00:00として扱う
            if not start_time or start_time == "" or start_time.lower() == "nan":
                return pd.to_datetime(event_date)
            
            try:
                # 時間をパース
                time_parts = start_time.split(":")
                if len(time_parts) >= 2:
                    hour = int(time_parts[0])
                    minute = int(time_parts[1])
                    if isinstance(event_date, pd.Timestamp):
                        return event_date.replace(hour=hour, minute=minute)
                    else:
                        date_obj = pd.to_datetime(event_date)
                        return date_obj.replace(hour=hour, minute=minute)
                else:
                    return pd.to_datetime(event_date)
            except:
                return pd.to_datetime(event_date)
        
        df_logs["sort_datetime"] = df_logs.apply(get_sort_datetime, axis=1)
        df_logs = df_logs.sort_values("sort_datetime", na_position='last')
        df_logs = df_logs.drop(columns=["sort_datetime"])
        
        # 各日を個別のイベントとして処理
        for _, row in df_logs.iterrows():
            event_date = row.get("date")
            event_id = _normalize_event_id(row.get("event_id", ""))
            staff_name = str(row.get("staff_name", "")).strip()
            leave_type = str(row.get("type", "")).strip()
            start_time = str(row.get("start_time", "")).strip()
            end_time = str(row.get("end_time", "")).strip()
            duration_hours = row.get("duration_hours", 0)
            remarks = row.get("remarks", "")
            reason = str(row.get("reason", "")).strip()
            if reason.lower() == "nan":
                reason = ""

            if pd.isna(event_date) or not event_id:
                continue

            # タイトルの生成（時間指定がある場合は時間も表示）
            # 1日休みかどうかを判定（08:30-17:00）
            is_full_day_leave = (start_time == "08:30" and end_time == "17:00")

            if reason:
                # 人間ドック・健康診断: 午前は職専免、午後に充当する休暇を併記
                title = f"{staff_name} - {reason}（午後{leave_type}）"
            elif is_full_day_leave:
                # 1日休みの場合: 名前 - one day
                title = f"{staff_name} - one day"
            elif start_time and end_time:
                # 時間指定の場合: 名前：開始時間-終了時間
                title = f"{staff_name}：{start_time}-{end_time}"
            else:
                # 時間が設定されていない場合: 名前 - 休暇種別
                title = f"{staff_name} - {leave_type}"
            
            # FullCalendarのstart/endフィールドの設定
            # 時間指定がある場合はallDay: Falseにして時間を含める
            if start_time and end_time and not is_full_day_leave:
                # 時間指定がある場合: 日付と時間を含める
                try:
                    time_parts = start_time.split(":")
                    end_time_parts = end_time.split(":")
                    if len(time_parts) >= 2 and len(end_time_parts) >= 2:
                        hour = int(time_parts[0])
                        minute = int(time_parts[1])
                        end_hour = int(end_time_parts[0])
                        end_minute = int(end_time_parts[1])
                        
                        start_datetime = event_date.replace(hour=hour, minute=minute)
                        end_datetime = event_date.replace(hour=end_hour, minute=end_minute)
                        
                        event_date_str = start_datetime.strftime("%Y-%m-%dT%H:%M:%S")
                        end_date_str = end_datetime.strftime("%Y-%m-%dT%H:%M:%S")
                        all_day = False
                    else:
                        event_date_str = event_date.strftime("%Y-%m-%d")
                        end_date_str = (event_date + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
                        all_day = True
                except:
                    event_date_str = event_date.strftime("%Y-%m-%d")
                    end_date_str = (event_date + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
                    all_day = True
            else:
                # 終日イベントの場合
                event_date_str = event_date.strftime("%Y-%m-%d")
                # FullCalendarではendは終了日の翌日を指定（排他的）
                end_date_str = (event_date + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
                all_day = True
            
            event = {
                "id": event_id,
                "title": title,
                "start": event_date_str,
                "end": end_date_str,
                "allDay": all_day,
                "color": leave_type_colors.get(reason or leave_type, "#95A5A6"),
                "resource": leave_type,
                "extendedProps": {
                    "event_id": event_id,
                    "staff_name": staff_name,
                    "leave_type": leave_type,
                    "reason": reason,
                    "start_date_display": event_date.strftime("%Y年%m月%d日"),
                    "end_date_display": event_date.strftime("%Y年%m月%d日"),
                    "time_range": f"{start_time} - {end_time}" if start_time and end_time else "",
                    "remarks": remarks,
                    "event_type": "attendance"
                }
            }
            calendar_events.append(event)
    
    # イベントをカレンダーイベントに変換（職員名なし、複数日対応）
    # イベントデータを時系列順にソート
    if not df_events.empty:
        # 日付と時間を組み合わせてソート用のdatetime列を作成
        def get_event_sort_datetime(row):
            """イベントの日付と時間を組み合わせてdatetimeオブジェクトを作成（ソート用）"""
            start_date_str = ""
            start_time = ""
            
            # start_dateの取得
            for col_name in df_events.columns:
                if "start_date" in col_name.lower():
                    val = row.get(col_name)
                    if val is not None and str(val).strip() != "" and str(val).strip().lower() != "nan":
                        start_date_str = str(val).strip()
                        break
            
            # start_timeの取得
            start_time = str(row.get("start_time", "")).strip() if row.get("start_time") and str(row.get("start_time")).strip() != "" and str(row.get("start_time")).strip().lower() != "nan" else ""
            
            if not start_date_str:
                return pd.NaT
            
            try:
                start_date = pd.to_datetime(start_date_str)
                
                # start_timeが空の場合は00:00として扱う
                if not start_time or start_time == "" or start_time.lower() == "nan":
                    return pd.to_datetime(start_date)
                
                # 時間をパース
                time_parts = start_time.split(":")
                if len(time_parts) >= 2:
                    hour = int(time_parts[0])
                    minute = int(time_parts[1])
                    if isinstance(start_date, pd.Timestamp):
                        return start_date.replace(hour=hour, minute=minute)
                    else:
                        date_obj = pd.to_datetime(start_date)
                        return date_obj.replace(hour=hour, minute=minute)
                else:
                    return pd.to_datetime(start_date)
            except:
                return pd.NaT
        
        df_events["sort_datetime"] = df_events.apply(get_event_sort_datetime, axis=1)
        df_events = df_events.sort_values("sort_datetime", na_position='last')
        df_events = df_events.drop(columns=["sort_datetime"])
    
    for _, row in df_events.iterrows():
        event_id = _normalize_event_id(row.get("event_id", ""))
        # 列名にスペースや特殊文字が含まれている可能性があるので、複数のパターンで取得を試みる
        start_date_str = ""
        end_date_str = ""
        
        # start_dateの取得を試みる（列名のバリエーションをチェック）
        for col_name in df_events.columns:
            if "start_date" in col_name.lower():
                val = row.get(col_name)
                if val is not None and str(val).strip() != "" and str(val).strip().lower() != "nan":
                    start_date_str = str(val).strip()
                    break
        
        # end_dateの取得を試みる（列名のバリエーションをチェック）
        # "end_date |" のような特殊文字を含む列名にも対応
        for col_name in df_events.columns:
            if "end_date" in col_name.lower():
                val = row.get(col_name)
                if val is not None and str(val).strip() != "" and str(val).strip().lower() != "nan":
                    end_date_str = str(val).strip()
                    break
        
        title = row.get("title", "")
        description = row.get("description", "")
        color = row.get("color", "#95A5A6")
        event_type = str(row.get("event_type", "")).strip()
        is_special_holiday = event_type == SPECIAL_HOLIDAY_EVENT_TYPE
        if is_special_holiday and (not color or str(color).strip() in ("", "#95A5A6")):
            color = SPECIAL_HOLIDAY_DEFAULT_COLOR
        start_time = str(row.get("start_time", "")).strip() if row.get("start_time") and str(row.get("start_time")).strip() != "" and str(row.get("start_time")).strip().lower() != "nan" else ""
        end_time = str(row.get("end_time", "")).strip() if row.get("end_time") and str(row.get("end_time")).strip() != "" and str(row.get("end_time")).strip().lower() != "nan" else ""
        
        if not start_date_str:
            continue
        
        # 終了日が設定されていない場合は開始日と同じにする
        if not end_date_str or end_date_str == "" or pd.isna(end_date_str) or end_date_str == "nan":
            end_date_str = start_date_str
        
        # 日付をdatetime型に変換
        try:
            start_date = pd.to_datetime(start_date_str)
            end_date = pd.to_datetime(end_date_str)
            end_date_formatted = end_date.strftime("%Y-%m-%d")
        except Exception as e:
            # 日付の変換に失敗した場合はそのまま使用
            start_date = pd.to_datetime(start_date_str) if start_date_str else None
            end_date = pd.to_datetime(end_date_str) if end_date_str and end_date_str != "" else start_date
            end_date_formatted = end_date_str if end_date_str and end_date_str != "" else start_date_str
        
        if start_date is None:
            continue
        
        # end_dateがNoneの場合はstart_dateと同じにする
        if end_date is None or pd.isna(end_date):
            end_date = start_date
        
        # 時間指定がある場合は時間を計算して判定
        duration_hours = 0
        if start_time and end_time:
            duration_hours = calculate_duration_hours(start_time, end_time)
        
        # タイトルの生成（時間指定がある場合は時間も表示）
        # 1日休み（08:30-17:00）の場合は時間を表示しない
        display_title = title
        is_full_day_event = False
        if is_special_holiday:
            display_title = title if str(title).strip() else "特休日"
            if not str(display_title).startswith("🏖"):
                display_title = f"🏖 {display_title}"
            is_full_day_event = True
        elif start_time and end_time:
            # 1日休みかどうかを判定（08:30-17:00）
            is_full_day_event = (start_time == "08:30" and end_time == "17:00")
            
            if not is_full_day_event:
                try:
                    duration_float = float(duration_hours)
                    is_partial_day = (duration_float < 8.0)
                except (ValueError, TypeError):
                    is_partial_day = False
                
                if is_partial_day:
                    # 時間指定の場合: イベント名：開始時間-終了時間
                    display_title = f"{title}：{start_time}-{end_time}"
        
        # FullCalendarのstart/endフィールドの設定
        # 時間指定がある場合はallDay: Falseにして時間を含める
        if start_time and end_time and not is_full_day_event:
            # 時間指定がある場合: 日付と時間を含める
            try:
                time_parts = start_time.split(":")
                end_time_parts = end_time.split(":")
                if len(time_parts) >= 2 and len(end_time_parts) >= 2:
                    hour = int(time_parts[0])
                    minute = int(time_parts[1])
                    end_hour = int(end_time_parts[0])
                    end_minute = int(end_time_parts[1])
                    
                    start_datetime = start_date.replace(hour=hour, minute=minute)
                    end_datetime = start_date.replace(hour=end_hour, minute=end_minute)
                    
                    # 終了時間が開始時間より前の場合は翌日とする
                    if end_datetime < start_datetime:
                        end_datetime = end_datetime + pd.Timedelta(days=1)
                    
                    start_date_formatted = start_datetime.strftime("%Y-%m-%dT%H:%M:%S")
                    end_date_exclusive = end_datetime.strftime("%Y-%m-%dT%H:%M:%S")
                    all_day = False
                else:
                    start_date_formatted = start_date.strftime("%Y-%m-%d")
                    end_date_exclusive = (start_date + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
                    all_day = True
            except:
                start_date_formatted = start_date.strftime("%Y-%m-%d")
                end_date_exclusive = (start_date + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
                all_day = True
        else:
            # 終日イベントの場合
            start_date_formatted = start_date.strftime("%Y-%m-%d")
            # FullCalendarではendは終了日の翌日を指定（排他的）
            end_date_exclusive = (end_date + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
            all_day = True
        
        # イベントオブジェクトの共通 extendedProps
        extended_props = {
            "event_id": event_id,
            "start_date": start_date.strftime("%Y-%m-%d"),
            "end_date": end_date_formatted,
            "event_title": title,
            "description": description,
            "event_color": color,
            "time_range": f"{start_time} - {end_time}" if start_time and end_time else "",
            "event_type": SPECIAL_HOLIDAY_EVENT_TYPE if is_special_holiday else "general_event",
        }

        # 複数日の一般イベントは土日を空欄にする（平日セグメントごとに分割表示）
        start_d = start_date.date() if hasattr(start_date, "date") else start_date
        end_d = end_date.date() if hasattr(end_date, "date") else end_date
        split_segments = (
            not is_special_holiday
            and all_day
            and end_d > start_d
            and _split_date_range_weekday_segments(start_d, end_d)
        )

        if split_segments:
            for seg_start, seg_end in split_segments:
                calendar_events.append({
                    "id": event_id,
                    "title": display_title,
                    "start": seg_start.strftime("%Y-%m-%d"),
                    "end": (seg_end + timedelta(days=1)).strftime("%Y-%m-%d"),
                    "allDay": True,
                    "color": color,
                    "resource": "event",
                    "extendedProps": extended_props,
                })
        else:
            event = {
                "id": event_id,
                "title": display_title,
                "start": start_date_formatted,
                "end": end_date_exclusive,
                "allDay": all_day,
                "color": color,
                "resource": "event",
                "extendedProps": extended_props,
            }
            calendar_events.append(event)
    
    # 日本の祝日を追加（前後1年分）
    today = date.today()
    start_range = date(today.year - 1, 1, 1)
    end_range = date(today.year + 1, 12, 31)
    
    current_date = start_range
    while current_date <= end_range:
        holiday_name = jpholiday.is_holiday_name(current_date)
        if holiday_name:
            holiday_event = {
                "title": f"🎌 {holiday_name}",
                "start": current_date.strftime("%Y-%m-%d"),
                "end": (current_date + timedelta(days=1)).strftime("%Y-%m-%d"),
                "allDay": True,
                "color": "#FFB6C1",  # 淡いピンク色（祝日背景）
                "textColor": "#000000",  # 文字色を黒に
                "resource": "holiday",
                "extendedProps": {
                    "holiday_name": holiday_name,
                    "event_type": "holiday"
                }
            }
            calendar_events.append(holiday_event)
        current_date += timedelta(days=1)
    
    # calendar_eventsを時系列順にソート（日付と時間を組み合わせて）
    def get_calendar_event_sort_key(event):
        """カレンダーイベントのソート用キーを取得"""
        start_str = event.get("start", "")
        extended_props = event.get("extendedProps", {})
        time_range = extended_props.get("time_range", "")
        
        if not start_str:
            return pd.Timestamp.max
        
        try:
            start_date = pd.to_datetime(start_str)
            
            # 時間範囲がある場合は時間を抽出
            if time_range and " - " in time_range:
                time_part = time_range.split(" - ")[0].strip()
                try:
                    time_parts = time_part.split(":")
                    if len(time_parts) >= 2:
                        hour = int(time_parts[0])
                        minute = int(time_parts[1])
                        return start_date.replace(hour=hour, minute=minute)
                except:
                    pass
            
            return start_date
        except:
            return pd.Timestamp.max
    
    # ソート実行
    calendar_events.sort(key=get_calendar_event_sort_key)
    
    # カレンダー表示オプション
    calendar_options = {
        "editable": False,
        "navLinks": True,
        "dayMaxEvents": False,  # 「+N more」にせず、1日分の予定をすべて表示
        "eventOrder": "start",  # 開始時間順に並べる
        "headerToolbar": {
            "left": "prev,next today",
            "center": "title",
            "right": "dayGridMonth,timeGridWeek,timeGridDay"
        },
        "initialView": "dayGridMonth",
        "locale": "ja",
        "fixedWeekCount": False,
        "expandRows": False,  # 週行をビュー全体の高さまで均等伸長しない
        "height": "auto",  # 各週の予定件数に応じた自然な高さ
    }

    # iframe の初期高さ不足対策（最終高さは描画後 JS で内容に合わせて調整）
    st.markdown(
        """
        <style>
        iframe[title="streamlit_calendar.calendar"] {
            min-height: 900px !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    
    # カレンダーを表示
    calendar_result = calendar(
        events=calendar_events,
        options=calendar_options,
        custom_css="""
        .fc-event-title {
            white-space: normal;
            word-wrap: break-word;
        }
        .fc-daygrid-event {
            font-size: 0.78rem;
            margin-bottom: 1px;
        }
        .fc-daygrid-day-frame {
            min-height: 0 !important;
        }
        .fc-daygrid-day-events {
            min-height: 0 !important;
        }
        .fc-daygrid-body tr {
            height: auto !important;
        }
        .fc-daygrid-body td {
            vertical-align: top;
        }
        """,
        key="main_attendance_calendar",
    )
    _apply_calendar_selection_from_result(calendar_result)

    clicked_event = st.session_state.get(CALENDAR_CLICK_SESSION_KEY)

    # イベントクリック時の詳細表示と編集・削除機能（カレンダーの直下に表示）
    if clicked_event:
        event_type = clicked_event.get("extendedProps", {}).get("event_type", "")
        event_id = _attendance_event_id_from_click(clicked_event)

        if event_type == "holiday":
            st.markdown("---")
            holiday_name = clicked_event.get("extendedProps", {}).get("holiday_name", "祝日")
            st.info(f"🎌 **{holiday_name}**")
            if st.button("✕ 閉じる", key="close_cal_holiday"):
                _clear_calendar_click_state()
                st.rerun()

        elif event_type == SPECIAL_HOLIDAY_EVENT_TYPE:
            st.markdown("---")
            event_title = clicked_event.get("extendedProps", {}).get("event_title", "特休日")
            description = clicked_event.get("extendedProps", {}).get("description", "")
            display_title = event_title if str(event_title).strip() else "特休日"
            desc_text = str(description).strip() if description is not None else ""
            if desc_text and desc_text.lower() != "nan":
                desc_md = desc_text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "  \n")
                st.info(f"🏖 **{display_title}**  \n{desc_md}")
            else:
                st.info(f"🏖 **{display_title}**")
            if st.button("✕ 閉じる", key="close_cal_special_holiday"):
                _clear_calendar_click_state()
                st.rerun()

        elif event_type == "attendance" and event_id:
            st.markdown("---")
            st.subheader("📝 休暇申請の詳細")

            staff_name = clicked_event.get("extendedProps", {}).get("staff_name", "不明")
            leave_type = clicked_event.get("extendedProps", {}).get("leave_type", "不明")
            reason = str(clicked_event.get("extendedProps", {}).get("reason", "") or "").strip()
            start_date_display = clicked_event.get("extendedProps", {}).get("start_date_display", "不明")
            end_date_display = clicked_event.get("extendedProps", {}).get("end_date_display", "不明")
            time_range = clicked_event.get("extendedProps", {}).get("time_range", "不明")
            remarks = clicked_event.get("extendedProps", {}).get("remarks", "なし")

            if start_date_display == end_date_display:
                period_display = start_date_display
            else:
                period_display = f"{start_date_display} 〜 {end_date_display}"

            if not st.session_state.get(f"editing_calendar_attendance_{event_id}", False):
                if reason:
                    st.info(
                        f"**職員**: {staff_name}  \n"
                        f"**事由**: {reason}（午前は職専免）  \n"
                        f"**午後に充当する休暇**: {leave_type}（4時間）  \n"
                        f"**期間**: {period_display}  \n"
                        f"**備考**: {remarks}"
                    )
                else:
                    st.info(
                        f"**職員**: {staff_name}  \n"
                        f"**休暇種別**: {leave_type}  \n"
                        f"**期間**: {period_display}  \n"
                        f"**時間**: {time_range}  \n"
                        f"**備考**: {remarks}"
                    )

                can_edit = _can_edit_attendance_record(staff_name)

                st.markdown("---")
                if can_edit:
                    col1, col2, col3 = st.columns([1, 1, 3])
                    with col1:
                        if st.button("✏️ 編集", key=f"edit_cal_att_{event_id}", type="secondary"):
                            st.session_state[f"editing_calendar_attendance_{event_id}"] = True
                            st.rerun()
                    with col2:
                        if st.button("🗑️ 削除", key=f"del_att_{event_id}", type="secondary"):
                            spreadsheet_id = get_spreadsheet_id()
                            if spreadsheet_id and delete_attendance_log(spreadsheet_id, event_id):
                                if leave_type == "代休":
                                    st.success("✅ 休暇申請を削除しました。代休残高に反映されます。")
                                else:
                                    st.success("✅ 休暇申請を削除しました。")
                                _clear_calendar_click_state(event_id)
                                st.rerun()
                            else:
                                st.error("❌ 削除に失敗しました。")
                    with col3:
                        if st.button("✕ 閉じる", key=f"close_cal_att_{event_id}", type="secondary"):
                            _clear_calendar_click_state(event_id)
                            st.rerun()
                else:
                    st.warning("この休暇申請を編集・削除できるのは、本人または管理者のみです。")
                    if st.button("✕ 閉じる", key=f"close_cal_att_readonly_{event_id}", type="secondary"):
                        _clear_calendar_click_state(event_id)
                        st.rerun()

            else:
                st.markdown("#### 休暇申請を編集")

                spreadsheet_id = get_spreadsheet_id()
                df_logs = read_attendance_logs(spreadsheet_id)
                attendance_row = df_logs[
                    df_logs["event_id"].astype(str).str.strip() == event_id
                ]

                if attendance_row.empty:
                    st.error("休暇申請データが見つかりません。")
                    _clear_calendar_click_state(event_id)
                    st.rerun()
                else:
                    existing_row = attendance_row.iloc[0]
                    edit_start_date_str = existing_row.get("date", "")
                    edit_leave_type = existing_row.get("type", leave_type)
                    edit_start_time_str = existing_row.get("start_time", "")
                    edit_end_time_str = existing_row.get("end_time", "")
                    edit_remarks = existing_row.get("remarks", "")
                    edit_reason = str(existing_row.get("reason", "") or "").strip()
                    if edit_reason.lower() == "nan":
                        edit_reason = ""

                    try:
                        edit_start_date = pd.to_datetime(edit_start_date_str).date()
                    except Exception:
                        edit_start_date = date.today()

                    if edit_reason in EXEMPT_REASONS:
                        # 人間ドック・健康診断のレコード：変更できる項目を絞る
                        st.info(
                            f"**事由**: {edit_reason}（午前は職専免）  \n"
                            f"**受診日**: {edit_start_date.strftime('%Y年%m月%d日')}  \n"
                            "午前は職専免、午後は選択した休暇を4時間取得します。"
                        )
                        st.caption(
                            "日付は変更できません。日付を変えたい場合は、この申請を削除してから再申請してください。"
                        )

                        default_afternoon = (
                            edit_leave_type
                            if edit_leave_type in EXEMPT_AFTERNOON_TYPES
                            else EXEMPT_AFTERNOON_TYPES[0]
                        )

                        with st.form(f"cal_edit_attendance_exempt_form_{event_id}"):
                            edit_afternoon_type_input = st.selectbox(
                                "午後に充当する休暇",
                                options=EXEMPT_AFTERNOON_TYPES,
                                index=EXEMPT_AFTERNOON_TYPES.index(default_afternoon),
                            )
                            edit_remarks_input = st.text_area(
                                "備考", value=edit_remarks if edit_remarks != "なし" else "", height=100
                            )

                            col_submit, col_cancel = st.columns([1, 3])
                            with col_submit:
                                submitted = st.form_submit_button("更新", type="primary")

                            if submitted:
                                # 事由の判定を先に置く（4.0h 固定）
                                duration_hours = EXEMPT_REASONS[edit_reason]["hours"]
                                day_equivalent = 0.5
                                start_str = "08:30"
                                end_str = "17:00"

                                ok, err_msg = _check_compensatory_leave_allowed(
                                    spreadsheet_id,
                                    staff_name,
                                    edit_afternoon_type_input,
                                    edit_start_date,
                                    duration_hours,
                                    exclude_event_ids=[event_id],
                                )
                                if not ok:
                                    st.error(err_msg)
                                elif delete_attendance_log(spreadsheet_id, event_id):
                                    log_data = {
                                        "event_id": str(uuid.uuid4()),
                                        "date": edit_start_date.strftime("%Y-%m-%d"),
                                        "staff_name": staff_name,
                                        "type": edit_afternoon_type_input,
                                        "start_time": start_str,
                                        "end_time": end_str,
                                        "duration_hours": duration_hours,
                                        "day_equivalent": day_equivalent,
                                        "fiscal_year": calculate_fiscal_year(edit_start_date),
                                        "remarks": edit_remarks_input,
                                        "reason": edit_reason,
                                    }
                                    if write_attendance_log(spreadsheet_id, log_data):
                                        if edit_afternoon_type_input == "代休":
                                            st.success("✅ 休暇申請を更新しました。代休残高に反映されます。")
                                        else:
                                            st.success("✅ 休暇申請を更新しました。")
                                        queue_balloons_on_next_run()
                                        _clear_calendar_click_state(event_id)
                                        st.rerun()
                                    else:
                                        st.error("❌ 更新に失敗しました。")
                                else:
                                    st.error("❌ 既存の休暇申請の削除に失敗しました。")

                            with col_cancel:
                                if st.form_submit_button("キャンセル"):
                                    _clear_calendar_click_state(event_id)
                                    st.rerun()

                    else:
                        col_date1, col_date2 = st.columns(2)
                        with col_date1:
                            edit_start = st.date_input("開始日", value=edit_start_date, key=f"cal_edit_att_start_{event_id}")
                        with col_date2:
                            edit_end = st.date_input(
                                "終了日",
                                value=edit_start,
                                min_value=edit_start,
                                key=f"cal_edit_att_end_{event_id}",
                                help="複数日にまたがる場合は終了日を設定してください",
                            )

                        try:
                            edit_start_time = datetime.strptime(edit_start_time_str, "%H:%M").time()
                        except Exception:
                            edit_start_time = datetime.strptime("08:30", "%H:%M").time()

                        try:
                            edit_end_time = datetime.strptime(edit_end_time_str, "%H:%M").time()
                        except Exception:
                            edit_end_time = datetime.strptime("17:00", "%H:%M").time()

                        with st.form(f"cal_edit_attendance_form_{event_id}"):
                            edit_leave_type_input = st.selectbox(
                                "休暇種別",
                                options=LEAVE_TYPES,
                                index=LEAVE_TYPES.index(edit_leave_type) if edit_leave_type in LEAVE_TYPES else 0,
                            )

                            col_time1, col_time2 = st.columns(2)
                            with col_time1:
                                edit_start_time_input = time_select(
                                    "開始時間", edit_start_time, key=f"cal_edit_att_start_time_{event_id}"
                                )
                            with col_time2:
                                edit_end_time_input = time_select(
                                    "終了時間", edit_end_time, key=f"cal_edit_att_end_time_{event_id}"
                                )

                            edit_remarks_input = st.text_area(
                                "備考", value=edit_remarks if edit_remarks != "なし" else "", height=100
                            )

                            col_submit, col_cancel = st.columns([1, 3])
                            with col_submit:
                                submitted = st.form_submit_button("更新", type="primary")

                            if submitted:
                                if edit_end < edit_start:
                                    st.error("終了日は開始日以降を選択してください。")
                                elif edit_end_time_input <= edit_start_time_input:
                                    st.error("終了時間は開始時間より後を選択してください。")
                                else:
                                    weekday_dates = _weekdays_in_date_range(edit_start, edit_end)
                                    if not weekday_dates:
                                        st.error("指定期間に平日が含まれていません（土日のみの期間は登録できません）。")
                                    else:
                                        start_str = edit_start_time_input.strftime("%H:%M")
                                        end_str = edit_end_time_input.strftime("%H:%M")
                                        if start_str == "08:30" and end_str == "17:00":
                                            duration_hours = 8.0
                                        else:
                                            duration_hours = calculate_duration_hours(start_str, end_str)
                                        day_equivalent = calculate_day_equivalent(duration_hours)
                                        total_hours = round(duration_hours * len(weekday_dates), 2)

                                        ok, err_msg = _check_compensatory_leave_allowed(
                                            spreadsheet_id,
                                            staff_name,
                                            edit_leave_type_input,
                                            edit_start,
                                            total_hours,
                                            exclude_event_ids=[event_id],
                                        )
                                        if not ok:
                                            st.error(err_msg)
                                        elif delete_attendance_log(spreadsheet_id, event_id):
                                            success_count = 0

                                            for current_date in weekday_dates:
                                                fiscal_year = calculate_fiscal_year(current_date)

                                                log_data = {
                                                    "event_id": str(uuid.uuid4()),
                                                    "date": current_date.strftime("%Y-%m-%d"),
                                                    "staff_name": staff_name,
                                                    "type": edit_leave_type_input,
                                                    "start_time": start_str,
                                                    "end_time": end_str,
                                                    "duration_hours": duration_hours,
                                                    "day_equivalent": day_equivalent,
                                                    "fiscal_year": fiscal_year,
                                                    "remarks": edit_remarks_input,
                                                }

                                                if write_attendance_log(spreadsheet_id, log_data):
                                                    success_count += 1

                                            if success_count == len(weekday_dates):
                                                if edit_leave_type_input == "代休":
                                                    st.success("✅ 休暇申請を更新しました。代休残高に反映されます。")
                                                else:
                                                    st.success("✅ 休暇申請を更新しました。")
                                                queue_balloons_on_next_run()
                                                _clear_calendar_click_state(event_id)
                                                st.rerun()
                                            else:
                                                st.error("❌ 更新に失敗しました。")
                                        else:
                                            st.error("❌ 既存の休暇申請の削除に失敗しました。")

                            with col_cancel:
                                if st.form_submit_button("キャンセル"):
                                    _clear_calendar_click_state(event_id)
                                    st.rerun()

        elif event_type == "general_event" and event_id:
            st.markdown("---")
            st.subheader("📅 イベントの詳細")
            
            event_title = clicked_event.get('extendedProps', {}).get('event_title', '不明')
            start_date_str = clicked_event.get('extendedProps', {}).get('start_date', '')
            end_date_str = clicked_event.get('extendedProps', {}).get('end_date', '')
            event_color = clicked_event.get('extendedProps', {}).get('event_color', '#4285F4')
            description = clicked_event.get('extendedProps', {}).get('description', 'なし')
            time_range = clicked_event.get('extendedProps', {}).get('time_range', '')
            description_md = str(description).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "  \n")
            
            # 日付のフォーマット
            try:
                # 空文字列やNoneの場合は開始日を使用
                if not end_date_str or end_date_str == "" or pd.isna(end_date_str) or end_date_str == "nan":
                    end_date_str = start_date_str
                
                start_date_display = pd.to_datetime(start_date_str).strftime("%Y年%m月%d日")
                end_date_display = pd.to_datetime(end_date_str).strftime("%Y年%m月%d日")
                if start_date_display == end_date_display:
                    period_display = start_date_display
                else:
                    period_display = f"{start_date_display} 〜 {end_date_display}"
            except Exception as e:
                # エラーの場合は開始日のみ表示
                try:
                    start_date_display = pd.to_datetime(start_date_str).strftime("%Y年%m月%d日")
                    period_display = start_date_display
                except:
                    period_display = "不明"
            
            # 編集モードでない場合は詳細表示
            if not st.session_state.get(f"editing_calendar_event_{event_id}", False):
                # 1日（08:30-17:00）の場合は時間を表示しない
                is_full_day_event = (time_range == "08:30 - 17:00")
                time_info = f"**時間**: {time_range}" if time_range and not is_full_day_event else ""
                st.info(f"""
                **イベント名**: {event_title}  
                **期間**: {period_display}  
                {time_info}
                **説明**: {description_md}
                """)
                
                # 編集・削除ボタン
                col1, col2, col3 = st.columns([1, 1, 3])
                with col1:
                    if st.button("✏️ 編集", key=f"edit_cal_evt_{event_id}", type="secondary"):
                        st.session_state[f"editing_calendar_event_{event_id}"] = True
                        st.rerun()
                with col2:
                    if st.button("🗑️ 削除", key=f"del_evt_{event_id}", type="secondary"):
                        spreadsheet_id = get_spreadsheet_id()
                        if spreadsheet_id and delete_event(spreadsheet_id, event_id):
                            st.success("✅ イベントを削除しました。")
                            _clear_calendar_click_state(event_id)
                            st.rerun()
                        else:
                            st.error("❌ 削除に失敗しました。")
                with col3:
                    if st.button("✕ 閉じる", key=f"close_cal_evt_{event_id}", type="secondary"):
                        _clear_calendar_click_state(event_id)
                        st.rerun()
            
            # 編集フォーム
            else:
                st.markdown("#### イベントを編集")
                
                # 日付の初期値を取得
                try:
                    edit_start_date = pd.to_datetime(start_date_str).date()
                except:
                    edit_start_date = date.today()
                
                try:
                    edit_end_date = pd.to_datetime(end_date_str).date()
                except:
                    edit_end_date = date.today()
                
                # 日付選択（フォームの外で）
                col_date1, col_date2 = st.columns(2)
                with col_date1:
                    edit_start = st.date_input("開始日", value=edit_start_date, key=f"cal_edit_start_{event_id}")
                with col_date2:
                    edit_end = st.date_input("終了日", 
                                            value=max(edit_end_date, edit_start),
                                            min_value=edit_start,
                                            key=f"cal_edit_end_{event_id}")
                
                # 時間の初期値を取得
                edit_start_time_str = time_range.split(" - ")[0] if time_range and " - " in time_range else "08:30"
                edit_end_time_str = time_range.split(" - ")[1] if time_range and " - " in time_range else "17:00"
                
                try:
                    edit_start_time = datetime.strptime(edit_start_time_str, "%H:%M").time()
                except:
                    edit_start_time = datetime.strptime("08:30", "%H:%M").time()
                
                try:
                    edit_end_time = datetime.strptime(edit_end_time_str, "%H:%M").time()
                except:
                    edit_end_time = datetime.strptime("17:00", "%H:%M").time()
                
                # その他の項目はフォーム内で
                with st.form(f"cal_edit_event_form_{event_id}"):
                    event_colors = [
                        {"name": "ブルー", "value": "#4285F4", "chip": "🟦"},
                        {"name": "グリーン", "value": "#34A853", "chip": "🟩"},
                        {"name": "イエロー", "value": "#FBBC05", "chip": "🟨"},
                        {"name": "レッド", "value": "#EA4335", "chip": "🟥"},
                        {"name": "パープル", "value": "#A142F4", "chip": "🟪"},
                        {"name": "ティール", "value": "#00ACC1", "chip": "🔷"},
                    ]
                    event_color_options = [c["value"] for c in event_colors]
                    event_color_name_map = {c["value"]: c["name"] for c in event_colors}
                    event_color_chip_map = {c["value"]: c["chip"] for c in event_colors}
                    col_edit1, col_edit2 = st.columns(2)
                    with col_edit1:
                        edit_title = st.text_input("イベント名", value=event_title)
                    with col_edit2:
                        default_index = event_color_options.index(event_color) if event_color in event_color_options else 0
                        edit_color = st.selectbox(
                            "色",
                            options=event_color_options,
                            format_func=lambda color: f"{event_color_chip_map.get(color, '⬜')} {event_color_name_map.get(color, 'カスタム')}",
                            index=default_index,
                            key=f"cal_edit_color_{event_id}",
                        )
                    
                    # 時間入力
                    col_time1, col_time2 = st.columns(2)
                    with col_time1:
                        edit_start_time_input = time_select(
                            "開始時間", edit_start_time, key=f"cal_edit_event_start_time_{event_id}"
                        )
                    with col_time2:
                        edit_end_time_input = time_select(
                            "終了時間", edit_end_time, key=f"cal_edit_event_end_time_{event_id}"
                        )
                    
                    edit_description = st.text_area("説明", value=description if description != 'なし' else '', height=100)
                    
                    col_submit, col_cancel = st.columns([1, 3])
                    with col_submit:
                        submitted = st.form_submit_button("更新", type="primary")
                    
                    if submitted:
                        if not edit_title:
                            st.warning("イベント名を入力してください。")
                        elif edit_end < edit_start:
                            st.error("終了日は開始日以降を選択してください。")
                        elif edit_end_time_input <= edit_start_time_input:
                            st.error("終了時間は開始時間より後を選択してください。")
                        else:
                            spreadsheet_id = get_spreadsheet_id()
                            updated_data = {
                                "event_id": event_id,
                                "start_date": edit_start.strftime("%Y-%m-%d"),
                                "end_date": edit_end.strftime("%Y-%m-%d"),
                                "title": edit_title,
                                "description": edit_description,
                                "color": edit_color,
                                "start_time": edit_start_time_input.strftime("%H:%M"),
                                "end_time": edit_end_time_input.strftime("%H:%M")
                            }
                            if spreadsheet_id and update_event(spreadsheet_id, event_id, updated_data):
                                st.success("✅ イベントを更新しました。")
                                queue_balloons_on_next_run()
                                del st.session_state[f"editing_calendar_event_{event_id}"]
                                st.rerun()
                            else:
                                st.error("❌ 更新に失敗しました。")
                
                # キャンセルボタン
                if st.button("キャンセル", key=f"cal_cancel_event_{event_id}"):
                    del st.session_state[f"editing_calendar_event_{event_id}"]
                    st.rerun()
    
    # 凡例を表示
    st.markdown("---")
    st.subheader("凡例")
    
    # 休暇種類の凡例を動的に生成（3列×3行のレイアウト）
    num_cols = 3
    leave_types_with_legend = LEAVE_TYPES + ["人間ドック", "健康診断", "祝日"]
    
    for row_idx in range(0, len(leave_types_with_legend), num_cols):
        cols = st.columns(num_cols)
        for col_idx in range(num_cols):
            if row_idx + col_idx < len(leave_types_with_legend):
                item = leave_types_with_legend[row_idx + col_idx]
                with cols[col_idx]:
                    if item == "祝日":
                        st.markdown('<div style="background-color: #FFB6C1; padding: 10px; border-radius: 5px; color: black; text-align: center;"><strong>🎌 祝日</strong></div>', unsafe_allow_html=True)
                    else:
                        # テキストの色を判定（背景色が薄い場合は黒、濃い場合は白）
                        bg_color = leave_type_colors.get(item, "#95A5A6")
                        # 色の明度を計算してテキスト色を決定
                        r = int(bg_color[1:3], 16)
                        g = int(bg_color[3:5], 16)
                        b = int(bg_color[5:7], 16)
                        brightness = (r * 299 + g * 587 + b * 114) / 1000
                        text_color = "black" if brightness > 128 else "white"
                        st.markdown(f'<div style="background-color: {bg_color}; padding: 10px; border-radius: 5px; color: {text_color}; text-align: center;"><strong>{item}</strong></div>', unsafe_allow_html=True)


def show_leave_application_page():
    """休暇申請ページを表示"""
    st.header("📝 休暇申請")
    
    if st.session_state.selected_user is None or st.session_state.selected_user == ADMIN_USER:
        st.warning("職員を選択してください。")
        return

    # 代休の残高（使用可能時間）を申請前に確認できるよう表示
    spreadsheet_id_for_balance = get_spreadsheet_id()
    if spreadsheet_id_for_balance:
        comp_balance = calculate_compensatory_balance(spreadsheet_id_for_balance, st.session_state.selected_user)
        st.caption(
            f"🕐 代休残高：積立 {comp_balance['overtime_hours']:.2f}h − 取得済み {comp_balance['comp_taken_hours']:.2f}h "
            f"＝ **使用可能な残高 {comp_balance['balance_hours']:.2f}h**"
        )

    # 日付選択（フォームの外で、リアルタイムに連動させる）
    col1, col2 = st.columns(2)
    with col1:
        start_date = st.date_input("開始日", value=date.today(), key="leave_start_date")
    with col2:
        end_date = st.date_input("終了日", 
                                 value=start_date,
                                 min_value=start_date,
                                 key="leave_end_date",
                                 help="複数日にまたがる場合は終了日を設定してください（土日は自動除外）")
    
    # 休暇種別の選択（フォーム外：人間ドック等の選択で追加入力を出し分けるため）
    leave_type = st.selectbox("休暇種別", APPLICATION_TYPES, key="leave_application_type")

    is_exempt_reason = leave_type in EXEMPT_REASONS
    exempt_afternoon_type = None
    if is_exempt_reason:
        exempt_afternoon_type = st.selectbox(
            "午後に充当する休暇",
            EXEMPT_AFTERNOON_TYPES,
            index=0,
            key="leave_application_exempt_afternoon",
        )
        st.info("午前は職専免、午後は選択した休暇を4時間取得します。")

    # 時間入力タイプの選択（人間ドック・健康診断では時刻は固定のため非表示）
    if is_exempt_reason:
        is_full_day = True
        time_input_type = "1日休み（8時間）"
    else:
        st.markdown("### 休暇時間の設定")

        time_input_type = st.radio(
            "時間の入力方法",
            options=["1日休み（8時間）", "時間を指定"],
            index=0,
            horizontal=True,
            help="1日休みは08:30-17:00で自動計算されます",
            key="time_input_type_leave"
        )

        is_full_day = (time_input_type == "1日休み（8時間）")

        if is_full_day:
            st.info("🕐 時間: 08:30 - 17:00")
        else:
            st.info("🕐 開始時間と終了時間を指定してください")

    st.markdown("---")

    with st.form("leave_application_form"):
        col1, col2 = st.columns(2)

        STAFF_MEMBERS = get_staff_list()

        with col1:
            staff_name = st.selectbox(
                "職員名",
                STAFF_MEMBERS,
                index=STAFF_MEMBERS.index(st.session_state.selected_user)
                if st.session_state.selected_user in STAFF_MEMBERS
                else 0,
                key="leave_application_staff",
            )
            if is_exempt_reason:
                st.text_input(
                    "休暇種別", value=leave_type, disabled=True,
                    key="leave_application_type_display",
                )
                st.caption(f"午後に充当する休暇：{exempt_afternoon_type}（4時間）")

        if (
            start_date < COMPENSATORY_LEAVE_EFFECTIVE_DATE
            and not staff_has_unrestricted_compensatory_leave(staff_name)
        ):
            st.info(
                f"**{COMPENSATORY_LEAVE_EFFECTIVE_DATE.strftime('%Y年%m月%d日')}より前**の休暇で従来の代休を取得する場合は、"
                "休暇種別「**その他**」を選び、備考に「代休」と記入してください。"
                "（システム上の「代休」は上記日以降の取得のみ選択できます。）"
            )

        with col2:
            if is_exempt_reason:
                start_time = datetime.strptime("08:30", "%H:%M").time()
                end_time = datetime.strptime("17:00", "%H:%M").time()
                st.write("")  # スペース調整
            elif not is_full_day:
                start_time = time_select("開始時間", "08:30")
                end_time = time_select("終了時間", "17:00")
            else:
                # 1日休みの場合は固定値
                start_time = datetime.strptime("08:30", "%H:%M").time()
                end_time = datetime.strptime("17:00", "%H:%M").time()
                st.write("")  # スペース調整

        remarks = st.text_area("備考", height=100)

        submitted = st.form_submit_button("申請を送信", type="primary")

        if submitted:
            # 1日休みの場合は時間を強制的に08:30-17:00に設定
            if is_full_day:
                start_time = datetime.strptime("08:30", "%H:%M").time()
                end_time = datetime.strptime("17:00", "%H:%M").time()

            # 日付の妥当性チェック
            if end_date < start_date:
                st.error("❌ 終了日は開始日以降を選択してください。")
                return

            # 時刻の妥当性チェック（1日休み・人間ドック等は固定値のため対象外）
            if not is_full_day and not is_exempt_reason and end_time <= start_time:
                st.error("❌ 終了時間は開始時間より後を選択してください。")
                return

            # 人間ドック・健康診断は1日のみ（複数日にまたがらない）
            if is_exempt_reason and start_date != end_date:
                st.error(
                    "❌ 人間ドック・健康診断は1日のみ申請できます。開始日と終了日を同じ日にしてください。"
                )
                return

            spreadsheet_id = get_spreadsheet_id()
            if not spreadsheet_id:
                st.error("スプレッドシートIDが設定されていません。サイドバーで設定してください。")
                return

            # 保存する種別と事由を決定
            #   通常申請 … type=選択した休暇種別、reason=空
            #   人間ドック等 … type=午後に充当する休暇、reason=事由
            record_type = exempt_afternoon_type if is_exempt_reason else leave_type
            record_reason = leave_type if is_exempt_reason else ""

            # 開始日から終了日までの各平日について登録（土日は除外）
            if is_exempt_reason:
                weekday_dates = [start_date]
            else:
                weekday_dates = _weekdays_in_date_range(start_date, end_date)
            if not weekday_dates:
                st.error("❌ 指定期間に平日が含まれていません（土日のみの期間は登録できません）。")
                return

            success_count = 0
            total_days = len(weekday_dates)

            # 時間は日付によって変わらないので先に計算（代休の残高チェック用）
            start_str = start_time.strftime("%H:%M")
            end_str = end_time.strftime("%H:%M")

            # 事由の判定を必ず先に置く（08:30-17:00 の 8.0h 分岐に吸い込まれないため）
            if record_reason in EXEMPT_REASONS:
                duration_hours = EXEMPT_REASONS[record_reason]["hours"]  # 4.0
            elif is_full_day and start_str == "08:30" and end_str == "17:00":
                duration_hours = 8.0
            else:
                duration_hours = calculate_duration_hours(start_str, end_str)

            if record_reason in EXEMPT_REASONS:
                day_equivalent = 0.5
            else:
                day_equivalent = calculate_day_equivalent(duration_hours)
            total_hours = round(duration_hours * total_days, 2)

            if record_type == "代休":
                ok, err_msg = _check_compensatory_leave_allowed(
                    spreadsheet_id,
                    staff_name,
                    "代休",
                    start_date,
                    total_hours,
                )
                if not ok:
                    st.error(err_msg)
                    return

            for current_date in weekday_dates:
                fiscal_year = calculate_fiscal_year(current_date)

                # ログデータを作成
                log_data = {
                    "event_id": str(uuid.uuid4()),
                    "date": current_date.strftime("%Y-%m-%d"),
                    "staff_name": staff_name,
                    "type": record_type,
                    "start_time": start_str,
                    "end_time": end_str,
                    "duration_hours": duration_hours,
                    "day_equivalent": day_equivalent,
                    "fiscal_year": fiscal_year,
                    "remarks": remarks,
                    "reason": record_reason,
                }

                # データベースに保存
                if write_attendance_log(spreadsheet_id, log_data):
                    success_count += 1

            if success_count == total_days:
                st.success("✅ 休暇申請が正常に登録されました！")
                st.balloons()
            elif success_count > 0:
                st.warning(f"一部の登録に失敗しました。（成功: {success_count}/{total_days}）")
            else:
                st.error("休暇申請の登録に失敗しました。")


def _build_compensatory_history(spreadsheet_id: str, staff_name: str) -> pd.DataFrame:
    """指定職員の残業・代休取得履歴を時系列（新しい順）で返す。event_id 列を含む。"""
    df_ot = read_overtime_logs(spreadsheet_id)
    df_att = read_attendance_logs(spreadsheet_id)
    target = str(staff_name).strip()

    items = []

    if not df_ot.empty and "staff_name" in df_ot.columns:
        df_ot = df_ot.copy()
        if "overtime_hours" in df_ot.columns:
            df_ot["overtime_hours"] = pd.to_numeric(df_ot["overtime_hours"], errors="coerce").fillna(0.0)
        if "approved" in df_ot.columns:
            df_ot["approved"] = df_ot["approved"].astype(str).str.strip()
        mask = df_ot["staff_name"].astype(str).str.strip() == target
        for _, r in df_ot[mask].iterrows():
            items.append(
                {
                    "event_id": str(r.get("event_id", "")),
                    "日付": r.get("date", ""),
                    "種別": "残業",
                    "時間": float(r.get("overtime_hours", 0.0)),
                    "増減": f"+{float(r.get('overtime_hours', 0.0)):.2f} h",
                    "承認": r.get("approved", ""),
                    "備考": r.get("remarks", ""),
                }
            )

    if not df_att.empty and "staff_name" in df_att.columns:
        df_att = df_att.copy()
        if "day_equivalent" in df_att.columns:
            df_att["day_equivalent"] = pd.to_numeric(df_att["day_equivalent"], errors="coerce").fillna(0.0)
        if "type" in df_att.columns:
            df_att["type"] = df_att["type"].astype(str).str.strip()
            mask = (df_att["staff_name"].astype(str).str.strip() == target) & (df_att["type"] == "代休")
            for _, r in df_att[mask].iterrows():
                hours_taken = pd.to_numeric(r.get("duration_hours"), errors="coerce")
                if pd.isna(hours_taken) or float(hours_taken) <= 0:
                    hours_taken = compensatory_days_to_hours(float(r.get("day_equivalent", 0.0)))
                else:
                    hours_taken = float(hours_taken)
                items.append(
                    {
                        "event_id": str(r.get("event_id", "")),
                        "日付": r.get("date", ""),
                        "種別": "代休取得",
                        "時間": hours_taken,
                        "増減": f"-{hours_taken:.2f} h",
                        "承認": "",
                        "備考": r.get("remarks", ""),
                    }
                )

    if not items:
        return pd.DataFrame(columns=["event_id", "日付", "種別", "時間", "増減", "承認", "備考"])

    hist = pd.DataFrame(items)
    hist["日付"] = pd.to_datetime(hist["日付"], errors="coerce")
    hist = hist.sort_values("日付", ascending=False)
    hist["日付"] = hist["日付"].dt.strftime("%Y-%m-%d")
    return hist


def _render_compensatory_history_table(hist: pd.DataFrame) -> None:
    if hist.empty:
        st.info("履歴がありません。")
        return
    st.dataframe(
        hist[["日付", "種別", "増減", "承認", "備考"]],
        hide_index=True,
        use_container_width=True,
        height=min(650, max(220, len(hist) * 35 + 20)),
    )


def show_overtime_compensation_page():
    """⏰ 残業・代休管理ページを表示"""
    st.header("⏰ 残業・代休管理")
    st.caption(
        f"※残業の積立・代休残高は **{COMPENSATORY_LEAVE_EFFECTIVE_DATE.strftime('%Y年%m月%d日')}以降**のデータのみを集計しています。"
        "それ以前は運用上「その他」申請で管理します。"
    )

    spreadsheet_id = get_spreadsheet_id()
    if not spreadsheet_id:
        st.error("スプレッドシートIDが設定されていません。サイドバーで設定してください。")
        return

    staff_selected = st.session_state.selected_user
    is_admin_view = staff_selected == ADMIN_USER and st.session_state.admin_authenticated

    # 管理者以外は「管理者ダッシュボード」タブ自体を非表示にする
    if is_admin_view:
        tab1, tab2, tab3 = st.tabs(
            ["⏰ 残業申請", "📌 積立・残高確認", "🛠 管理者ダッシュボード"]
        )
    else:
        tab1, tab2 = st.tabs(["⏰ 残業申請", "📌 積立・残高確認"])
        tab3 = None

    # ---------------------------
    # セクションA：残業申請（職員）
    # ---------------------------
    with tab1:
        if not staff_selected or staff_selected == ADMIN_USER:
            st.warning("職員を選択してください（残業申請は職員向けです）。")
        else:
            staff_name = staff_selected

            # リアルタイム計算のため、フォーム外に入力を置く
            overtime_date = st.date_input("残業日", value=date.today(), key="overtime_date")

            overtime_input_type = st.radio(
                "残業時間の入力方法",
                options=["時間を指定", "1日（8時間）"],
                index=0,
                horizontal=True,
                help="週末・祝日に1日出勤した場合は「1日（8時間）」を選んでください",
                key="overtime_input_type",
            )

            overtime_hours = 0.0
            if overtime_input_type == "1日（8時間）":
                st.info("🕐 1日分（8時間）として申請します。")
                overtime_hours = 8.0
            else:
                col1, col2 = st.columns(2)
                with col1:
                    start_time = st.time_input(
                        "開始時間",
                        value=datetime.strptime("17:00", "%H:%M").time(),
                        key="overtime_start_time",
                    )
                with col2:
                    end_time = st.time_input(
                        "終了時間",
                        value=datetime.strptime("19:00", "%H:%M").time(),
                        key="overtime_end_time",
                    )

                start_str = start_time.strftime("%H:%M")
                end_str = end_time.strftime("%H:%M")

                if end_time <= start_time:
                    st.error("終了時間は開始時間以降を選択してください。")
                else:
                    overtime_hours = calculate_duration_hours(start_str, end_str)

            balance = calculate_compensatory_balance(spreadsheet_id, staff_name)
            balance_hours_preview = balance["balance_hours"]

            if balance_hours_preview < 0:
                st.error(f"## 🔴 代休 残高：{balance_hours_preview:.2f} h （超過取得）")
            elif not staff_has_unrestricted_compensatory_leave(staff_name) and balance_hours_preview < 4.0:
                st.warning(f"## 🟡 代休 残高：{balance_hours_preview:.2f} h （残りわずかです）")
            else:
                st.success(f"## 🟢 代休 残高：{balance_hours_preview:.2f} h （使用可能）")

            colm1, colm2 = st.columns(2)
            colm1.metric("残業時間（申請）", f"{overtime_hours:.2f} h")
            colm2.metric("承認済み残業積立（累計・参考）", f"{balance['overtime_hours']:.2f} h")

            st.caption(
                "※「積立（累計）」は過去の承認済み残業の合計で、代休を使っても減りません。"
                "残業申請は承認されて初めて積立・残高に反映されます（見込み表示）。"
            )

            with st.form("overtime_application_form"):
                remarks = st.text_area("残業理由", height=120, placeholder="例：診療対応、カンファ準備、学会準備など")
                submitted = st.form_submit_button("申請を送信", type="primary", use_container_width=True)

                if submitted:
                    if overtime_hours <= 0:
                        st.error("残業時間が0のため申請できません。")
                        return

                    log_data = {
                        "event_id": str(uuid.uuid4()),
                        "date": overtime_date.strftime("%Y-%m-%d"),
                        "staff_name": staff_name,
                        "overtime_hours": overtime_hours,
                        "approved": "pending",
                        "approved_by": "",
                        "remarks": remarks,
                    }

                    if write_overtime_log(spreadsheet_id, log_data):
                        st.success("✅ 残業申請を送信しました（承認待ち）。")
                        queue_balloons_on_next_run()
                        st.rerun()
                    else:
                        st.error("❌ 残業申請の保存に失敗しました。")

    # ---------------------------
    # セクションB：自分の積立・残高確認（職員）
    # ---------------------------
    with tab2:
        if not staff_selected or staff_selected == ADMIN_USER:
            st.warning("職員を選択してください（積立・残高確認は職員向けです）。")
        else:
            staff_name = staff_selected
            if staff_has_unrestricted_compensatory_leave(staff_name):
                st.info(
                    "※あなたの代休は申請時に残高・適用開始日の制限がありません。"
                    "この画面の数値は参考（集計は全職員と同じルール）です。"
                )
            balance = calculate_compensatory_balance(spreadsheet_id, staff_name)

            earned_hours = balance["overtime_hours"]
            taken_hours = balance["comp_taken_hours"]
            balance_hours = balance["balance_hours"]
            is_unrestricted = staff_has_unrestricted_compensatory_leave(staff_name)

            # 「使用可能な残高」だけを大きく色付きで強調表示（積立・取得済みは参考値として小さく表示）
            if balance_hours < 0:
                st.error(f"## 🔴 代休 残高：{balance_hours:.2f} h （超過取得）")
            elif not is_unrestricted and balance_hours < 4.0:
                st.warning(f"## 🟡 代休 残高：{balance_hours:.2f} h （残りわずかです）")
            else:
                st.success(f"## 🟢 代休 残高：{balance_hours:.2f} h （使用可能）")

            colm1, colm2 = st.columns(2)
            colm1.metric("残業積立時間（累計・参考）", f"{earned_hours:.2f} h")
            colm2.metric("代休取得済み時間（参考）", f"{taken_hours:.2f} h")

            if earned_hours > 0:
                consumption = min(max(taken_hours / earned_hours, 0.0), 1.0)
                st.progress(
                    int(consumption * 100),
                    text=f"消化状況: {taken_hours:.2f}/{earned_hours:.2f} h",
                )
            else:
                st.progress(0, text="付与（承認済み残業）がありません")

            st.divider()
            st.subheader("履歴一覧（時系列）")
            _render_compensatory_history_table(_build_compensatory_history(spreadsheet_id, staff_name))

    # ---------------------------
    # セクションC：管理者（全職員＋承認待ち）
    # ---------------------------
    if tab3 is not None:
        with tab3:
            if staff_selected != ADMIN_USER or not st.session_state.admin_authenticated:
                st.warning("管理者専用です。管理者として認証してください。")
            else:
                st.subheader("全職員の代休残高一覧")

                staff_list = get_staff_list()
                rows = []
                for staff in staff_list:
                    bal = calculate_compensatory_balance(spreadsheet_id, staff)
                    rows.append(
                        {
                            "職員名": staff,
                            "残業積立時間（h）": bal["overtime_hours"],
                            "取得済み代休時間（h）": bal["comp_taken_hours"],
                            "残高時間（h）": bal["balance_hours"],
                            "承認待ち残業時間（h）": bal["pending_hours"],
                        }
                    )

                df_balance = pd.DataFrame(rows)
                if df_balance.empty:
                    st.info("データがありません。")
                else:
                    st.dataframe(
                        style_compensatory_balance_table(df_balance),
                        hide_index=True,
                        use_container_width=True,
                    )

                st.divider()
                st.subheader("職員別 履歴一覧（時系列）")

                if not staff_list:
                    st.info("職員が登録されていません。")
                else:
                    hist_staff = st.selectbox("職員を選択", staff_list, key="admin_ot_history_staff")
                    hist = _build_compensatory_history(spreadsheet_id, hist_staff)
                    _render_compensatory_history_table(hist)

                    approved_hist = hist[(hist["種別"] == "残業") & (hist["承認"] == "approved")]
                    if not approved_hist.empty:
                        st.markdown("##### 🗑 承認済み残業の取り消し（削除）")
                        st.caption(
                            "誤って承認した残業申請を削除します。削除すると積立・残高から差し引かれ、元に戻せません。"
                        )
                        for _, r in approved_hist.iterrows():
                            event_id = r["event_id"]
                            label = f"{r['日付']} / {r['時間']:.2f}h"
                            if r["備考"]:
                                label += f" / {r['備考']}"
                            with st.expander(label):
                                confirm = st.checkbox(
                                    "この承認済み残業を削除することを確認しました",
                                    key=f"ot_del_confirm_{event_id}",
                                )
                                if st.button(
                                    "🗑 削除",
                                    key=f"ot_delete_{event_id}",
                                    type="secondary",
                                    disabled=not confirm or not event_id,
                                ):
                                    if delete_overtime_log(spreadsheet_id, event_id):
                                        st.success("削除しました。")
                                        st.rerun()
                                    else:
                                        st.error("削除に失敗しました。")

                st.divider()
                st.subheader("承認待ちの残業申請")

                df_ot = read_overtime_logs(spreadsheet_id)
                if df_ot.empty or "approved" not in df_ot.columns:
                    st.info("承認待ちの残業申請はありません。")
                else:
                    df_ot = df_ot.copy()
                    df_ot["approved"] = df_ot["approved"].astype(str).str.strip()
                    df_ot["overtime_hours"] = pd.to_numeric(df_ot.get("overtime_hours", 0.0), errors="coerce").fillna(0.0)
                    df_ot["date"] = pd.to_datetime(df_ot.get("date", ""), errors="coerce")
                    pending_df = df_ot[(df_ot["approved"] == "pending")].sort_values("date", ascending=False)

                    if pending_df.empty:
                        st.info("承認待ちの残業申請はありません。")
                    else:
                        for _, r in pending_df.iterrows():
                            event_id = str(r.get("event_id", ""))
                            staff_name = str(r.get("staff_name", ""))
                            od = r.get("date", "")
                            date_str = ""
                            try:
                                date_str = pd.to_datetime(od).strftime("%Y-%m-%d")
                            except Exception:
                                date_str = str(od) if od else ""

                            overtime_hours = float(r.get("overtime_hours", 0.0))
                            remarks = r.get("remarks", "")

                            with st.expander(f"{staff_name} / {date_str} / {overtime_hours:.2f}h"):
                                st.write(f"**理由**: {remarks}" if remarks else "**理由**: （なし）")
                                col_btn1, col_btn2 = st.columns(2)
                                with col_btn1:
                                    if st.button("✅ 承認", key=f"ot_approve_{event_id}", type="primary"):
                                        ok = update_overtime_log(
                                            spreadsheet_id,
                                            event_id,
                                            {
                                                "approved": "approved",
                                                "approved_by": ADMIN_USER,
                                            },
                                        )
                                        if ok:
                                            st.success("承認しました。")
                                            st.rerun()
                                        else:
                                            st.error("承認に失敗しました。")
                                with col_btn2:
                                    if st.button("❌ 却下", key=f"ot_reject_{event_id}", type="secondary"):
                                        ok = update_overtime_log(
                                            spreadsheet_id,
                                            event_id,
                                            {
                                                "approved": "rejected",
                                                "approved_by": ADMIN_USER,
                                            },
                                        )
                                        if ok:
                                            st.success("却下しました。")
                                            st.rerun()
                                        else:
                                            st.error("却下に失敗しました。")


def show_events_page():
    """イベントページを表示"""
    st.header("📅 イベント")
    event_colors = [
        {"name": "ブルー", "value": "#4285F4", "chip": "🟦"},
        {"name": "グリーン", "value": "#34A853", "chip": "🟩"},
        {"name": "イエロー", "value": "#FBBC05", "chip": "🟨"},
        {"name": "レッド", "value": "#EA4335", "chip": "🟥"},
        {"name": "パープル", "value": "#A142F4", "chip": "🟪"},
        {"name": "ティール", "value": "#00ACC1", "chip": "🔷"},
    ]
    event_color_options = [c["value"] for c in event_colors]
    event_color_name_map = {c["value"]: c["name"] for c in event_colors}
    event_color_chip_map = {c["value"]: c["chip"] for c in event_colors}

    def _preserve_newlines_for_markdown(text):
        """Markdown表示で改行を保持するため、行末に2スペース改行を付与する。"""
        if text is None:
            return ""
        normalized = str(text).replace("\r\n", "\n").replace("\r", "\n")
        return "  \n".join(normalized.split("\n"))
    
    spreadsheet_id = get_spreadsheet_id()
    if not spreadsheet_id:
        st.error("スプレッドシートIDが設定されていません。サイドバーで設定してください。")
        return
    
    # イベント登録フォーム
    with st.expander("📝 新しいイベントを登録", expanded=False):
        # 日付選択（フォームの外で、リアルタイムに連動させる）
        col1, col2 = st.columns(2)
        with col1:
            start_date = st.date_input("開始日", value=date.today(), key="event_start_date")
        with col2:
            end_date = st.date_input("終了日", 
                                     value=start_date,
                                     min_value=start_date,
                                     key="event_end_date",
                                     help="複数日にまたがる場合は終了日を設定してください（土日はカレンダー上で空欄）")
        
        # 時間入力タイプの選択
        st.markdown("### 時間の設定")
        
        event_time_input_type = st.radio(
            "時間の入力方法",
            options=["1日", "時間を指定"],
            index=0,
            horizontal=True,
            help="1日は08:30-17:00で自動計算されます",
            key="event_time_input_type"
        )
        
        is_event_full_day = (event_time_input_type == "1日")
        
        if is_event_full_day:
            st.info("🕐 時間: 08:30 - 17:00")
        else:
            st.info("🕐 開始時間と終了時間を指定してください")
        
        st.markdown("---")
        
        with st.form("event_form"):
            col1, col2 = st.columns(2)
            
            with col1:
                event_title = st.text_input("イベント名", placeholder="例: 会議、研修、イベントなど")
            
            with col2:
                event_color = st.selectbox(
                    "色",
                    options=event_color_options,
                    format_func=lambda color: f"{event_color_chip_map.get(color, '⬜')} {event_color_name_map.get(color, 'カスタム')}",
                    index=0,
                    help="イベントの表示色を選択",
                )
            
            # 時間入力
            if not is_event_full_day:
                col3, col4 = st.columns(2)
                with col3:
                    event_start_time = time_select("開始時間", "08:30")
                with col4:
                    event_end_time = time_select("終了時間", "17:00")
            else:
                # 1日休みの場合は固定値
                event_start_time = datetime.strptime("08:30", "%H:%M").time()
                event_end_time = datetime.strptime("17:00", "%H:%M").time()
            
            description = st.text_area("説明", height=100, placeholder="イベントの詳細や備考")
            
            submitted = st.form_submit_button("イベントを登録", type="primary")
            
            if submitted:
                if not event_title:
                    st.warning("イベント名を入力してください。")
                elif end_date < start_date:
                    st.error("❌ 終了日は開始日以降を選択してください。")
                elif end_date > start_date and not _weekdays_in_date_range(start_date, end_date):
                    st.error("❌ 指定期間に平日が含まれていません（土日のみの期間は登録できません）。")
                elif not is_event_full_day and event_end_time <= event_start_time:
                    st.error("❌ 終了時間は開始時間より後を選択してください。")
                else:
                    # 1日休みの場合は時間を強制的に08:30-17:00に設定
                    if is_event_full_day:
                        event_start_time = datetime.strptime("08:30", "%H:%M").time()
                        event_end_time = datetime.strptime("17:00", "%H:%M").time()
                    
                    event_data = {
                        "event_id": str(uuid.uuid4()),
                        "start_date": start_date.strftime("%Y-%m-%d"),
                        "end_date": end_date.strftime("%Y-%m-%d"),
                        "title": event_title,
                        "description": description,
                        "color": event_color,
                        "start_time": event_start_time.strftime("%H:%M"),
                        "end_time": event_end_time.strftime("%H:%M")
                    }
                    
                    if write_event(spreadsheet_id, event_data):
                        st.success("イベントが登録されました！")
                        st.balloons()
                        # フォーム送信後は自動的にリロードされるため、st.rerun()は不要
                    else:
                        st.error("イベントの登録に失敗しました。")

    # 要望によりイベント一覧は非表示
    return
    
    # イベント一覧表示
    st.subheader("イベント一覧")
    df = read_events(spreadsheet_id)
    
    if df.empty:
        st.info("まだイベントが登録されていません。")
    else:
        # 時系列順にソート（日付と時間を組み合わせて）
        if "start_date" in df.columns:
            df["start_date"] = pd.to_datetime(df["start_date"], errors="coerce")
            
            # 日付と時間を組み合わせたdatetime列を作成してソート
            def combine_datetime(row):
                """日付と時間を組み合わせてdatetimeオブジェクトを作成"""
                start_date = row.get("start_date")
                start_time = row.get("start_time", "")
                
                if pd.isna(start_date):
                    return pd.NaT
                
                # start_timeが空の場合は00:00として扱う
                if not start_time or str(start_time).strip() == "" or str(start_time).strip().lower() == "nan":
                    return pd.to_datetime(start_date)
                
                try:
                    # 時間をパース
                    time_parts = str(start_time).strip().split(":")
                    if len(time_parts) >= 2:
                        hour = int(time_parts[0])
                        minute = int(time_parts[1])
                        # 日付と時間を組み合わせ
                        if isinstance(start_date, pd.Timestamp):
                            return start_date.replace(hour=hour, minute=minute)
                        else:
                            date_obj = pd.to_datetime(start_date)
                            return date_obj.replace(hour=hour, minute=minute)
                    else:
                        return pd.to_datetime(start_date)
                except:
                    return pd.to_datetime(start_date)
            
            df["sort_datetime"] = df.apply(combine_datetime, axis=1)
            df = df.sort_values("sort_datetime", na_position='last')
            # ソート用の列を削除
            df = df.drop(columns=["sort_datetime"])
        
        # カード型レイアウトで表示
        for idx, row in df.iterrows():
            event_id = row.get('event_id', '')
            
            with st.container():
                st.markdown("---")
                col1, col2 = st.columns([4, 1])
                with col1:
                    start_d = row.get("start_date", "")
                    end_d = row.get("end_date", "")
                    
                    # 日付のフォーマット処理
                    try:
                        if pd.notna(start_d):
                            if isinstance(start_d, str):
                                start_date_obj = pd.to_datetime(start_d)
                            elif hasattr(start_d, 'strftime'):
                                start_date_obj = start_d
                            else:
                                start_date_obj = pd.to_datetime(str(start_d))
                            start_d_formatted = start_date_obj.strftime("%Y年%m月%d日")
                        else:
                            start_d_formatted = "不明"
                            
                        if pd.notna(end_d):
                            if isinstance(end_d, str):
                                end_date_obj = pd.to_datetime(end_d)
                            elif hasattr(end_d, 'strftime'):
                                end_date_obj = end_d
                            else:
                                end_date_obj = pd.to_datetime(str(end_d))
                            end_d_formatted = end_date_obj.strftime("%Y年%m月%d日")
                        else:
                            end_d_formatted = "不明"
                    except:
                        start_d_formatted = str(start_d) if start_d else "不明"
                        end_d_formatted = str(end_d) if end_d else "不明"
                    
                    # 期間の表示
                    if start_d_formatted == end_d_formatted:
                        date_str = f"{start_d_formatted}"
                    else:
                        date_str = f"{start_d_formatted} 〜 {end_d_formatted}"
                    
                    st.markdown(f"### {row.get('title', 'タイトルなし')}")
                    st.markdown(f"**期間**: {date_str}")
                    # 時間の表示（1日（08:30-17:00）の場合は表示しない）
                    start_time = row.get("start_time", "")
                    end_time = row.get("end_time", "")
                    if start_time and end_time:
                        # 1日休みかどうかを判定（08:30-17:00）
                        is_full_day_event = (str(start_time).strip() == "08:30" and str(end_time).strip() == "17:00")
                        if not is_full_day_event:
                            st.markdown(f"**時間**: {start_time} - {end_time}")
                    if row.get("description"):
                        description_md = _preserve_newlines_for_markdown(row.get("description"))
                        st.markdown(f"**説明**: {description_md}")
                with col2:
                    color = row.get("color", "#95A5A6")
                    st.markdown(f'<div style="background-color: {color}; padding: 20px; border-radius: 5px; min-height: 50px;"></div>', unsafe_allow_html=True)
                
                # 編集・削除ボタン
                col_btn1, col_btn2, col_btn3 = st.columns([1, 1, 4])
                with col_btn1:
                    if st.button("✏️ 編集", key=f"edit_event_{event_id}_{idx}", type="secondary"):
                        st.session_state[f"editing_event_{event_id}"] = True
                        st.rerun()
                with col_btn2:
                    if st.button("🗑️ 削除", key=f"delete_event_{event_id}_{idx}", type="secondary"):
                        if delete_event(spreadsheet_id, event_id):
                            st.success("イベントを削除しました。")
                            st.rerun()
                        else:
                            st.error("削除に失敗しました。")
                
                # 編集フォーム
                if st.session_state.get(f"editing_event_{event_id}", False):
                    st.markdown("#### イベントを編集")
                    
                    # 日付の初期値を取得
                    try:
                        edit_start_date = pd.to_datetime(row.get('start_date')).date()
                    except:
                        edit_start_date = date.today()
                    
                    try:
                        edit_end_date = pd.to_datetime(row.get('end_date')).date()
                    except:
                        edit_end_date = date.today()
                    
                    # 日付選択（フォームの外で、連動させる）
                    col_date1, col_date2 = st.columns(2)
                    with col_date1:
                        edit_start = st.date_input("開始日", value=edit_start_date, key=f"edit_start_{event_id}_{idx}")
                    with col_date2:
                        edit_end = st.date_input("終了日", 
                                                value=max(edit_end_date, edit_start),
                                                min_value=edit_start,
                                                key=f"edit_end_{event_id}_{idx}")
                    
                    # 時間の初期値を取得
                    edit_start_time_str = row.get("start_time", "08:30")
                    edit_end_time_str = row.get("end_time", "17:00")
                    
                    try:
                        edit_start_time = datetime.strptime(edit_start_time_str, "%H:%M").time()
                    except:
                        edit_start_time = datetime.strptime("08:30", "%H:%M").time()
                    
                    try:
                        edit_end_time = datetime.strptime(edit_end_time_str, "%H:%M").time()
                    except:
                        edit_end_time = datetime.strptime("17:00", "%H:%M").time()
                    
                    # その他の項目はフォーム内で
                    with st.form(f"edit_event_form_{event_id}_{idx}"):
                        col_edit1, col_edit2 = st.columns(2)
                        with col_edit1:
                            edit_title = st.text_input("イベント名", value=row.get('title', ''))
                        with col_edit2:
                            current_event_color = row.get("color", "#4285F4")
                            default_index = event_color_options.index(current_event_color) if current_event_color in event_color_options else 0
                            edit_color = st.selectbox(
                                "色",
                                options=event_color_options,
                                format_func=lambda color: f"{event_color_chip_map.get(color, '⬜')} {event_color_name_map.get(color, 'カスタム')}",
                                index=default_index,
                                key=f"edit_event_color_{event_id}_{idx}",
                            )
                        
                        # 時間入力
                        col_time1, col_time2 = st.columns(2)
                        with col_time1:
                            edit_start_time_input = time_select("開始時間", edit_start_time, key=f"edit_start_time_{event_id}_{idx}")
                        with col_time2:
                            edit_end_time_input = time_select("終了時間", edit_end_time, key=f"edit_end_time_{event_id}_{idx}")
                        
                        edit_description = st.text_area("説明", value=row.get('description', ''), height=100)
                        
                        col_submit, col_cancel = st.columns([1, 3])
                        with col_submit:
                            submitted = st.form_submit_button("更新", type="primary")
                        
                        if submitted:
                            if not edit_title:
                                st.warning("イベント名を入力してください。")
                            elif edit_end < edit_start:
                                st.error("終了日は開始日以降を選択してください。")
                            elif edit_end_time_input <= edit_start_time_input:
                                st.error("終了時間は開始時間より後を選択してください。")
                            else:
                                updated_data = {
                                    "event_id": event_id,
                                    "start_date": edit_start.strftime("%Y-%m-%d"),
                                    "end_date": edit_end.strftime("%Y-%m-%d"),
                                    "title": edit_title,
                                    "description": edit_description,
                                    "color": edit_color,
                                    "start_time": edit_start_time_input.strftime("%H:%M"),
                                    "end_time": edit_end_time_input.strftime("%H:%M")
                                }
                                if update_event(spreadsheet_id, event_id, updated_data):
                                    st.success("イベントを更新しました。")
                                    queue_balloons_on_next_run()
                                    del st.session_state[f"editing_event_{event_id}"]
                                    st.rerun()
                                else:
                                    st.error("更新に失敗しました。")
                    
                    # キャンセルボタン
                    if st.button("キャンセル", key=f"cancel_event_{event_id}_{idx}"):
                        del st.session_state[f"editing_event_{event_id}"]
                        st.rerun()
                
                st.markdown("")


def show_bulletin_board_page():
    """掲示板ページを表示"""
    st.header("📋 掲示板")

    bulletin_colors = [
        {"name": "サンシャイン", "value": "#FEF3C7", "chip": "🟨"},
        {"name": "ミント", "value": "#D1FAE5", "chip": "🟩"},
        {"name": "スカイ", "value": "#DBEAFE", "chip": "🟦"},
        {"name": "ラベンダー", "value": "#EDE9FE", "chip": "🟪"},
        {"name": "ローズ", "value": "#FCE7F3", "chip": "🌸"},
        {"name": "ピーチ", "value": "#FFEDD5", "chip": "🟧"},
    ]
    color_options = [c["value"] for c in bulletin_colors]
    color_name_map = {c["value"]: c["name"] for c in bulletin_colors}
    color_chip_map = {c["value"]: c["chip"] for c in bulletin_colors}

    def _linkify_text(text):
        """本文内URLをクリック可能なリンクに変換し、改行を保持する。"""
        normalized = str(text).replace("\r\n", "\n").replace("\r", "\n")
        escaped = html.escape(normalized)
        url_pattern = re.compile(r"(https?://[^\s<]+)")
        linked = url_pattern.sub(
            r'<a href="\1" target="_blank" rel="noopener noreferrer">\1</a>',
            escaped,
        )
        return linked.replace("\n", "<br>")
    
    spreadsheet_id = get_spreadsheet_id()
    if not spreadsheet_id:
        st.error("スプレッドシートIDが設定されていません。サイドバーで設定してください。")
        return
    
    # 投稿フォーム
    with st.expander("📝 新しい投稿を作成", expanded=False):
        with st.form("bulletin_post_form"):
            title = st.text_input("タイトル")
            content = st.text_area("本文", height=150)
            selected_color = st.selectbox(
                "付箋の色",
                options=color_options,
                format_func=lambda color: f"{color_chip_map.get(color, '⬜')} {color_name_map.get(color, 'カスタム')}",
                index=0,
            )
            submitted = st.form_submit_button("投稿", type="primary")
            
            if submitted:
                if not title or not content:
                    st.warning("タイトルと本文を入力してください。")
                elif st.session_state.selected_user is None:
                    st.warning("ユーザーを選択してください。")
                else:
                    post_data = {
                        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "author": st.session_state.selected_user,
                        "title": title,
                        "content": content,
                        "bulletin_color": selected_color,
                    }
                    
                    if write_bulletin_post(spreadsheet_id, post_data):
                        st.success("投稿が完了しました！")
                        st.rerun()
                    else:
                        st.error("投稿に失敗しました。")
    
    # 投稿一覧表示
    st.subheader("投稿一覧")
    df = read_bulletin_board(spreadsheet_id)
    
    if df.empty:
        st.info("まだ投稿がありません。最初の投稿を作成してみましょう！")
    else:
        # 新しい投稿が先頭になるよう時系列で並べる
        if "timestamp" in df.columns:
            df = df.copy()
            df["_timestamp_sort"] = pd.to_datetime(df["timestamp"], errors="coerce")
            df = df.sort_values(by=["_timestamp_sort", "timestamp"], ascending=[False, False], na_position="last")
            df = df.drop(columns=["_timestamp_sort"])

        # カード型レイアウトで表示
        for idx, row in df.iterrows():
            post_id = row.get('post_id', '')
            
            with st.container():
                st.markdown("---")
                col1, col2 = st.columns([3, 1])
                with col1:
                    title = row.get("title", "タイトルなし")
                    post_color = row.get("bulletin_color", "#FEF3C7")
                    safe_title = html.escape(str(title))
                    safe_content = _linkify_text(row.get("content", ""))
                    st.markdown(
                        f"""
                        <div style="background:{post_color}; border:1px solid rgba(0,0,0,0.08); border-radius:14px; padding:16px 18px; box-shadow:0 8px 16px rgba(0,0,0,0.06);">
                            <h3 style="margin:0 0 10px 0;">{safe_title}</h3>
                            <div style="line-height:1.7;">{safe_content}</div>
                        </div>
                        """,
                        unsafe_allow_html=True,
                    )
                with col2:
                    st.caption(f"**投稿者**: {row.get('author', '不明')}")
                    st.caption(f"**日時**: {row.get('timestamp', '不明')}")
                
                # 編集・削除ボタン
                col_btn1, col_btn2, col_btn3 = st.columns([1, 1, 4])
                with col_btn1:
                    if st.button("✏️ 編集", key=f"edit_{post_id}_{idx}", type="secondary"):
                        st.session_state[f"editing_{post_id}"] = True
                        st.rerun()
                with col_btn2:
                    if st.button("🗑️ 削除", key=f"delete_{post_id}_{idx}", type="secondary"):
                        if delete_bulletin_post(spreadsheet_id, post_id):
                            st.success("投稿を削除しました。")
                            st.rerun()
                        else:
                            st.error("削除に失敗しました。")
                
                # 編集フォーム
                if st.session_state.get(f"editing_{post_id}", False):
                    with st.form(f"edit_form_{post_id}_{idx}"):
                        st.markdown("#### 投稿を編集")
                        edit_title = st.text_input("タイトル", value=row.get('title', ''))
                        edit_content = st.text_area("本文", value=row.get('content', ''), height=150)
                        current_color = row.get("bulletin_color", "#FEF3C7")
                        default_index = color_options.index(current_color) if current_color in color_options else 0
                        edit_color = st.selectbox(
                            "付箋の色",
                            options=color_options,
                            format_func=lambda color: f"{color_chip_map.get(color, '⬜')} {color_name_map.get(color, 'カスタム')}",
                            index=default_index,
                            key=f"edit_color_{post_id}_{idx}",
                        )
                        
                        col_submit, col_cancel = st.columns([1, 3])
                        with col_submit:
                            submitted = st.form_submit_button("更新", type="primary")
                        
                        if submitted:
                            if not edit_title or not edit_content:
                                st.warning("タイトルと本文を入力してください。")
                            else:
                                updated_data = {
                                    "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                    "author": row.get('author', ''),
                                    "title": edit_title,
                                    "content": edit_content,
                                    "bulletin_color": edit_color,
                                }
                                if update_bulletin_post(spreadsheet_id, post_id, updated_data):
                                    st.success("投稿を更新しました。")
                                    queue_balloons_on_next_run()
                                    del st.session_state[f"editing_{post_id}"]
                                    st.rerun()
                                else:
                                    st.error("更新に失敗しました。")
                    
                    # キャンセルボタン
                    if st.button("キャンセル", key=f"cancel_{post_id}_{idx}"):
                        del st.session_state[f"editing_{post_id}"]
                        st.rerun()
                
                st.markdown("")


def show_kibetu_list_page():
    """研修医データ 期別リスト作成ページを表示"""
    import json

    def _normalize_kibetu_period(v):
        """期の値を int に揃えて比較する（JSON・localStorage 経由で str になることがある）"""
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return v

    # セッション状態の初期化
    if "kibetu_result" not in st.session_state:
        st.session_state.kibetu_result = None
    if "kibetu_filename" not in st.session_state:
        st.session_state.kibetu_filename = None
    if "kibetu_show_restored" not in st.session_state:
        st.session_state.kibetu_show_restored = False
    
    # localStorageにデータがある場合、HTMLコンポーネントで直接表示
    # これにより、ページリフレッシュ後もデータが保持される
    if not st.session_state.kibetu_result:
        # localStorageからデータを読み込んで表示するHTMLコンポーネント（フルスクリーン対応）
        localStorage_display = """
        <!DOCTYPE html>
        <html>
        <head>
            <style>
                * { margin: 0; padding: 0; box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; }
                body { background: #f8f9fa; min-height: 100vh; }
                .hidden { display: none !important; }
                
                /* トップバー */
                .top-bar {
                    display: flex;
                    justify-content: space-between;
                    align-items: center;
                    padding: 1rem;
                    background: white;
                    border-radius: 12px;
                    margin-bottom: 1rem;
                    box-shadow: 0 2px 10px rgba(0,0,0,0.05);
                }
                .top-bar h1 {
                    font-size: 1.5rem;
                    color: #2d3748;
                    display: flex;
                    align-items: center;
                    gap: 0.5rem;
                }
                .btn-upload {
                    background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                    color: white;
                    border: none;
                    padding: 0.75rem 1.5rem;
                    border-radius: 8px;
                    font-weight: 600;
                    cursor: pointer;
                    font-size: 0.95rem;
                    display: flex;
                    align-items: center;
                    gap: 0.5rem;
                    transition: transform 0.2s, box-shadow 0.2s;
                }
                .btn-upload:hover {
                    transform: translateY(-2px);
                    box-shadow: 0 4px 15px rgba(102, 126, 234, 0.4);
                }
                
                
                /* 結果表示用スタイル */
                .results-container { padding: 0; }
                .file-info {
                    background: linear-gradient(135deg, #70AD47 0%, #8bc34a 100%);
                    color: white;
                    padding: 0.5rem 1rem;
                    border-radius: 8px;
                    margin-bottom: 1rem;
                    display: inline-flex;
                    align-items: center;
                    gap: 0.5rem;
                    font-size: 0.9rem;
                }
                .metrics-row { display: flex; gap: 1rem; margin-bottom: 1.5rem; flex-wrap: wrap; }
                .metric-card {
                    flex: 1;
                    min-width: 180px;
                    background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                    color: white;
                    padding: 1.5rem;
                    border-radius: 12px;
                    text-align: center;
                    box-shadow: 0 4px 15px rgba(102, 126, 234, 0.2);
                }
                .metric-card h3 { font-size: 2.5rem; margin-bottom: 0.25rem; }
                .metric-card p { font-size: 0.9rem; opacity: 0.9; }
                .period-buttons { display: flex; flex-wrap: wrap; gap: 0.5rem; margin-bottom: 1.5rem; }
                .period-btn {
                    padding: 0.6rem 1.2rem;
                    border: 2px solid #667eea;
                    background: white;
                    color: #667eea;
                    border-radius: 8px;
                    cursor: pointer;
                    font-size: 1rem;
                    font-weight: 500;
                    transition: all 0.2s;
                }
                .period-btn:hover { background: #f0f4ff; }
                .period-btn.active { background: #667eea; color: white; }
                .period-content { background: white; border-radius: 12px; padding: 1rem; box-shadow: 0 2px 10px rgba(0,0,0,0.05); }
                .period-title-bar {
                    background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                    color: white;
                    padding: 1rem;
                    border-radius: 10px;
                    margin-bottom: 1rem;
                    display: flex;
                    justify-content: space-between;
                    align-items: center;
                }
                .table-header {
                    background: linear-gradient(135deg, #70AD47 0%, #8bc34a 100%);
                    color: white;
                    padding: 0.75rem 1rem;
                    border-radius: 8px 8px 0 0;
                    display: flex;
                    font-weight: 600;
                }
                .table-header > div:first-child { flex: 2; }
                .table-header > div:nth-child(2) { flex: 1; text-align: center; }
                .table-header > div:last-child { flex: 4; }
                .stat-row {
                    display: flex;
                    padding: 0.75rem 1rem;
                    border-bottom: 1px solid #eee;
                }
                .stat-row:nth-child(even) { background: #f8f9fa; }
                .stat-category { flex: 2; font-weight: 500; color: #2d3748; }
                .stat-count { flex: 1; text-align: center; font-weight: 700; color: #667eea; }
                .stat-names { flex: 4; color: #718096; font-size: 0.9rem; }
                .total-row {
                    background: linear-gradient(135deg, #ffc107 0%, #ff9800 100%);
                    color: white;
                    padding: 0.75rem 1rem;
                    border-radius: 0 0 8px 8px;
                    display: flex;
                    font-weight: 700;
                }
                .action-bar { margin-top: 1rem; text-align: center; }
                .btn-new-file {
                    background: #6c757d;
                    color: white;
                    border: none;
                    padding: 0.75rem 2rem;
                    border-radius: 8px;
                    cursor: pointer;
                    font-size: 1rem;
                }
                .btn-new-file:hover { background: #5a6268; }
                
                /* タブ切り替え */
                .view-tabs {
                    display: flex;
                    gap: 0.5rem;
                    margin-bottom: 1.5rem;
                    background: white;
                    padding: 0.5rem;
                    border-radius: 10px;
                    box-shadow: 0 2px 10px rgba(0,0,0,0.05);
                }
                .view-tab {
                    flex: 1;
                    padding: 0.75rem 1rem;
                    border: none;
                    background: transparent;
                    color: #718096;
                    border-radius: 8px;
                    cursor: pointer;
                    font-size: 1rem;
                    font-weight: 500;
                    transition: all 0.2s;
                }
                .view-tab:hover { background: #f0f4ff; color: #667eea; }
                .view-tab.active {
                    background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                    color: white;
                }
                
                /* 全体集計表 */
                .summary-table-container {
                    background: white;
                    border-radius: 12px;
                    padding: 1rem;
                    box-shadow: 0 2px 10px rgba(0,0,0,0.05);
                    overflow-x: auto;
                }
                .summary-table {
                    width: 100%;
                    border-collapse: collapse;
                    font-size: 0.85rem;
                }
                .summary-table th {
                    background: linear-gradient(135deg, #70AD47 0%, #8bc34a 100%);
                    color: white;
                    padding: 0.6rem 0.5rem;
                    text-align: center;
                    font-weight: 600;
                    white-space: nowrap;
                }
                .summary-table td {
                    padding: 0.5rem;
                    text-align: center;
                    border-bottom: 1px solid #eee;
                }
                .summary-table tr:nth-child(even) { background: #f8f9fa; }
                .summary-table tr:hover { background: #f0f4ff; }
                .summary-table .period-col { font-weight: 700; color: #667eea; }
                .summary-table .total-row {
                    background: linear-gradient(135deg, #ffc107 0%, #ff9800 100%) !important;
                    color: white;
                    font-weight: 700;
                }
                .summary-table .total-row td { color: white; }
                
                /* 元データテーブル */
                .original-data-section {
                    margin-top: 2rem;
                    background: white;
                    border-radius: 12px;
                    padding: 1rem;
                    box-shadow: 0 2px 10px rgba(0,0,0,0.05);
                }
                .original-data-section h3 {
                    color: #2d3748;
                    margin-bottom: 1rem;
                    padding-bottom: 0.5rem;
                    border-bottom: 2px solid #667eea;
                }
                .data-table {
                    width: 100%;
                    border-collapse: collapse;
                    font-size: 0.8rem;
                }
                .data-table th {
                    background: linear-gradient(135deg, #4472C4 0%, #5a8fd4 100%);
                    color: white;
                    padding: 0.5rem 0.4rem;
                    text-align: center;
                    font-weight: 600;
                    white-space: nowrap;
                    position: sticky;
                    top: 0;
                }
                .data-table td {
                    padding: 0.4rem;
                    text-align: center;
                    border-bottom: 1px solid #eee;
                    white-space: nowrap;
                }
                .data-table tr:nth-child(even) { background: #f8f9fa; }
                .data-table tr:hover { background: #e8f0fe; }
                .data-table-wrapper {
                    overflow-x: auto;
                    max-height: none;
                }
            </style>
        </head>
        <body>
            <!-- トップバー（常に表示） -->
            <div class="top-bar" id="top-bar">
                <h1>📊 期別リスト</h1>
                <button class="btn-upload" onclick="clearAndReload()">
                    <span>📤</span> 新しいファイルをアップロード
                </button>
            </div>
            
            
            <!-- 結果表示エリア -->
            <div id="results-container" class="hidden results-container">
                <!-- 結果がJavaScriptで動的に挿入される -->
            </div>
            
            <!-- データがない場合のアップロード画面 -->
            <div id="no-data-container" class="hidden" style="text-align: center; padding: 2rem 1rem;">
                <div style="
                    background: white;
                    border-radius: 15px;
                    padding: 2rem;
                    max-width: 600px;
                    margin: 0 auto;
                    box-shadow: 0 4px 15px rgba(0,0,0,0.1);
                ">
                    <div style="font-size: 3rem; margin-bottom: 1rem;">📊</div>
                    <h2 style="color: #2d3748; margin-bottom: 0.5rem;">期別リスト</h2>
                    <p style="color: #718096; margin-bottom: 1.5rem;">研修医マスターファイルをアップロードして<br>各期ごとのリストと集計結果を表示します</p>
                    <p style="color: #667eea; font-weight: 500;">↓ 下のアップローダーからファイルを選択してください ↓</p>
                </div>
            </div>
            
            <script>
                let currentData = null;
                let currentFileName = null;
                let selectedPeriod = null;
                let currentView = 'summary'; // 'summary' or 'detail'
                
                /** localStorage 経由だと period が文字列になることがあり、=== で一致しない */
                function sameKi(a, b) {
                    if (a == null || b == null) return false;
                    const na = Number(a), nb = Number(b);
                    if (!Number.isNaN(na) && !Number.isNaN(nb)) return na === nb;
                    return String(a) === String(b);
                }
                
                function init() {
                    const savedData = localStorage.getItem('kibetu_list_result');
                    const savedFileName = localStorage.getItem('kibetu_list_filename');
                    
                    if (savedData && savedFileName) {
                        try {
                            currentData = JSON.parse(savedData);
                            currentFileName = savedFileName;
                            // データがあれば即座に結果を表示
                            document.getElementById('results-container').classList.remove('hidden');
                            document.getElementById('no-data-container').classList.add('hidden');
                            renderResults();
                        } catch(e) {
                            console.error('データの解析に失敗:', e);
                            showNoDataScreen();
                        }
                    } else {
                        showNoDataScreen();
                    }
                }
                
                function showNoDataScreen() {
                    document.getElementById('no-data-container').classList.remove('hidden');
                    document.getElementById('results-container').classList.add('hidden');
                    document.getElementById('top-bar').querySelector('h1').textContent = '📊 期別リスト';
                }
                
                function clearAndReload() {
                    localStorage.removeItem('kibetu_list_result');
                    localStorage.removeItem('kibetu_list_filename');
                    window.location.reload();
                }
                
                function renderResults() {
                    if (!currentData) return;
                    
                    const periods = currentData.periods || [];
                    const summaryStats = currentData.summary_statistics || [];
                    
                    if (periods.length > 0 && selectedPeriod == null) {
                        selectedPeriod = periods[0].period;
                    }
                    
                    // 総数を計算
                    let totalAll = 0;
                    let totalsByCategory = {
                        '研修中': 0,
                        '沖縄出身_沖縄内_転出・修了': 0,
                        '沖縄出身_沖縄外_転出・修了': 0,
                        '沖縄外出身_沖縄内_転出・修了': 0,
                        '沖縄外出身_沖縄外_転出・修了': 0,
                        '中断': 0,
                        '退職': 0
                    };
                    summaryStats.forEach(s => {
                        const periodTotal = (s['研修中'] || 0) + (s['沖縄出身_沖縄内_転出・修了'] || 0) + 
                                   (s['沖縄出身_沖縄外_転出・修了'] || 0) + (s['沖縄外出身_沖縄内_転出・修了'] || 0) + 
                                   (s['沖縄外出身_沖縄外_転出・修了'] || 0) + (s['中断'] || 0) + (s['退職'] || 0);
                        totalAll += periodTotal;
                        Object.keys(totalsByCategory).forEach(key => {
                            totalsByCategory[key] += (s[key] || 0);
                        });
                    });
                    
                    let html = `
                        <div style="display: flex; align-items: center; gap: 1rem; margin-bottom: 1rem; flex-wrap: wrap;">
                            <div class="file-info">
                                <span>📁</span>
                                <span>${currentFileName}</span>
                            </div>
                        </div>
                        
                        <!-- タブ切り替え -->
                        <div class="view-tabs">
                            <button class="view-tab ${currentView === 'summary' ? 'active' : ''}" onclick="switchView('summary')">📈 全体集計表</button>
                            <button class="view-tab ${currentView === 'detail' ? 'active' : ''}" onclick="switchView('detail')">📋 各期の詳細</button>
                        </div>
                    `;
                    
                    if (currentView === 'summary') {
                        // 全体集計表を表示
                        html += `
                            <div class="summary-table-container">
                                <h3 style="margin-bottom: 1rem; color: #2d3748;">📈 全期集計サマリー</h3>
                                <table class="summary-table">
                                    <thead>
                                        <tr>
                                            <th>期</th>
                                            <th>総数</th>
                                            <th>研修中</th>
                                            <th>沖縄出身→<br>沖縄内</th>
                                            <th>沖縄出身→<br>沖縄外</th>
                                            <th>沖縄外出身→<br>沖縄内</th>
                                            <th>沖縄外出身→<br>沖縄外</th>
                                            <th>中断</th>
                                            <th>退職</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                        `;
                        
                        summaryStats.forEach(s => {
                            const periodTotal = (s['研修中'] || 0) + (s['沖縄出身_沖縄内_転出・修了'] || 0) + 
                                       (s['沖縄出身_沖縄外_転出・修了'] || 0) + (s['沖縄外出身_沖縄内_転出・修了'] || 0) + 
                                       (s['沖縄外出身_沖縄外_転出・修了'] || 0) + (s['中断'] || 0) + (s['退職'] || 0);
                            html += `
                                <tr>
                                    <td class="period-col">${s['期']}期</td>
                                    <td><strong>${periodTotal}</strong></td>
                                    <td>${s['研修中'] || 0}</td>
                                    <td>${s['沖縄出身_沖縄内_転出・修了'] || 0}</td>
                                    <td>${s['沖縄出身_沖縄外_転出・修了'] || 0}</td>
                                    <td>${s['沖縄外出身_沖縄内_転出・修了'] || 0}</td>
                                    <td>${s['沖縄外出身_沖縄外_転出・修了'] || 0}</td>
                                    <td>${s['中断'] || 0}</td>
                                    <td>${s['退職'] || 0}</td>
                                </tr>
                            `;
                        });
                        
                        // 合計行
                        html += `
                                        <tr class="total-row">
                                            <td>合計</td>
                                            <td><strong>${totalAll}</strong></td>
                                            <td>${totalsByCategory['研修中']}</td>
                                            <td>${totalsByCategory['沖縄出身_沖縄内_転出・修了']}</td>
                                            <td>${totalsByCategory['沖縄出身_沖縄外_転出・修了']}</td>
                                            <td>${totalsByCategory['沖縄外出身_沖縄内_転出・修了']}</td>
                                            <td>${totalsByCategory['沖縄外出身_沖縄外_転出・修了']}</td>
                                            <td>${totalsByCategory['中断']}</td>
                                            <td>${totalsByCategory['退職']}</td>
                                        </tr>
                                    </tbody>
                                </table>
                            </div>
                        `;
                    } else {
                        // 各期の詳細を表示
                        html += `
                            <h3 style="margin-bottom: 0.75rem; color: #2d3748;">📋 期を選択</h3>
                            <div class="period-buttons">
                        `;
                        
                        periods.forEach(p => {
                            const isActive = sameKi(p.period, selectedPeriod) ? 'active' : '';
                            html += `<button class="period-btn ${isActive}" onclick="selectPeriod(${JSON.stringify(p.period)})">${p.period}期</button>`;
                        });
                        
                        html += `</div><div class="period-content">`;
                        
                        // 選択された期のデータ
                        const periodData = periods.find(p => sameKi(p.period, selectedPeriod));
                        if (periodData) {
                            const stats = periodData.statistics || {};
                            const names = periodData.names_by_category || {};
                            const total = (stats['研修中'] || 0) + (stats['沖縄出身_沖縄内_転出・修了'] || 0) + 
                                         (stats['沖縄出身_沖縄外_転出・修了'] || 0) + (stats['沖縄外出身_沖縄内_転出・修了'] || 0) + 
                                         (stats['沖縄外出身_沖縄外_転出・修了'] || 0) + (stats['中断'] || 0) + (stats['退職'] || 0);
                            
                            html += `
                                <div class="period-title-bar">
                                    <div>
                                        <h2 style="font-size: 1.25rem; margin: 0;">${selectedPeriod}期 集計結果</h2>
                                        <p style="font-size: 0.85rem; opacity: 0.9; margin: 0;">研修医の進路状況と名前リスト</p>
                                    </div>
                                    <div style="background: rgba(255,255,255,0.2); padding: 0.75rem 1rem; border-radius: 8px; text-align: center;">
                                        <div style="font-size: 1.5rem; font-weight: 700;">${total}</div>
                                        <div style="font-size: 0.75rem;">総数</div>
                                    </div>
                                </div>
                                <div class="table-header">
                                    <div>カテゴリ</div>
                                    <div>人数</div>
                                    <div>名前リスト</div>
                                </div>
                            `;
                            
                            const categories = [
                                { key: '研修中', label: '研修中', color: '#667eea' },
                                { key: '沖縄出身_沖縄内_転出・修了', label: '沖縄出身 → 沖縄内（転出・修了）', color: '#70AD47' },
                                { key: '沖縄出身_沖縄外_転出・修了', label: '沖縄出身 → 沖縄外（転出・修了）', color: '#4472C4' },
                                { key: '沖縄外出身_沖縄内_転出・修了', label: '沖縄外出身 → 沖縄内（転出・修了）', color: '#9370DB' },
                                { key: '沖縄外出身_沖縄外_転出・修了', label: '沖縄外出身 → 沖縄外（転出・修了）', color: '#FF6B6B' },
                                { key: '中断', label: '中断', color: '#95A5A6' },
                                { key: '退職', label: '退職', color: '#E74C3C' }
                            ];
                            
                            categories.forEach(cat => {
                                const count = stats[cat.key] || 0;
                                const nameList = names[cat.key] || [];
                                const namesText = nameList.length > 0 ? nameList.join('、') : '－';
                                html += `
                                    <div class="stat-row" style="border-left: 4px solid ${cat.color};">
                                        <div class="stat-category">${cat.label}</div>
                                        <div class="stat-count">${count}名</div>
                                        <div class="stat-names">${namesText}</div>
                                    </div>
                                `;
                            });
                            
                            html += `
                                <div class="total-row">
                                    <div style="flex: 2;">合計</div>
                                    <div style="flex: 1; text-align: center;">${total}名</div>
                                    <div style="flex: 4;"></div>
                                </div>
                            `;
                            
                            // 元データテーブルを追加
                            const originalData = periodData.data || [];
                            if (originalData.length > 0) {
                                const headers = ['年度', '学年', '名前', 'ふりがな', '性別', '専門科', '進路', '動向調査', '本籍', '出身大学'];
                                
                                html += `
                                    <div class="original-data-section">
                                        <h3>📋 ${selectedPeriod}期 研修医一覧（${originalData.length}名）</h3>
                                        <div class="data-table-wrapper">
                                            <table class="data-table">
                                                <thead>
                                                    <tr>
                                `;
                                
                                headers.forEach(h => {
                                    html += `<th>${h}</th>`;
                                });
                                
                                html += `
                                                    </tr>
                                                </thead>
                                                <tbody>
                                `;
                                
                                originalData.forEach(row => {
                                    html += '<tr>';
                                    headers.forEach(h => {
                                        const value = row[h] || '';
                                        html += `<td>${value}</td>`;
                                    });
                                    html += '</tr>';
                                });
                                
                                html += `
                                                </tbody>
                                            </table>
                                        </div>
                                    </div>
                                `;
                            }
                        }
                        
                        html += `</div>`;
                    }
                    
                    document.getElementById('results-container').innerHTML = html;
                }
                
                function switchView(view) {
                    currentView = view;
                    renderResults();
                }
                
                function selectPeriod(period) {
                    const n = Number(period);
                    selectedPeriod = Number.isNaN(n) ? period : n;
                    currentView = 'detail';
                    renderResults();
                }
                
                init();
            </script>
        </body>
        </html>
        """
        
        # HTMLコンポーネントを表示（スクロールなしで全体表示）
        # localStorageにデータがある場合は結果を表示、ない場合はアップロード案内を表示
        st.components.v1.html(localStorage_display, height=2000, scrolling=False)
        
        # HTML内で「新しいファイルをアップロード」がクリックされた場合、
        # localStorageがクリアされてページがリロードされる
        
        # Streamlit file uploaderも表示（localStorageが空の場合に使用）
        st.markdown("#### Streamlitアップローダー")
    
    # モダンなカスタムCSS
    st.markdown("""
    <style>
    /* 期別リスト専用スタイル */
    .kibetu-header {
        background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
        color: white;
        padding: 2rem;
        border-radius: 15px;
        margin-bottom: 2rem;
        box-shadow: 0 10px 30px rgba(102, 126, 234, 0.3);
    }
    .kibetu-header h1 {
        margin: 0;
        font-size: 1.8rem;
        font-weight: 600;
    }
    .kibetu-header p {
        margin: 0.5rem 0 0 0;
        opacity: 0.9;
    }
    
    .stat-card {
        background: white;
        border-radius: 12px;
        padding: 1.5rem;
        box-shadow: 0 4px 15px rgba(0, 0, 0, 0.08);
        border-left: 4px solid #667eea;
        margin-bottom: 1rem;
    }
    
    .stat-row {
        display: flex;
        align-items: center;
        padding: 0.75rem 1rem;
        border-radius: 8px;
        margin-bottom: 0.5rem;
        transition: all 0.2s ease;
    }
    .stat-row:hover {
        background: #f8f9ff;
    }
    .stat-row-even {
        background: #f8f9fa;
    }
    .stat-row-odd {
        background: white;
    }
    
    .stat-category {
        flex: 2;
        font-weight: 500;
        color: #2d3748;
    }
    .stat-count {
        flex: 1;
        text-align: center;
        font-weight: 700;
        color: #667eea;
        font-size: 1.1rem;
    }
    .stat-names {
        flex: 4;
        color: #718096;
        font-size: 0.9rem;
        line-height: 1.6;
    }
    
    .total-row {
        background: linear-gradient(135deg, #ffc107 0%, #ff9800 100%);
        color: white;
        font-weight: 700;
        padding: 1rem;
        border-radius: 8px;
        margin-top: 1rem;
    }
    
    .period-title {
        background: linear-gradient(135deg, #4472C4 0%, #5a8fd4 100%);
        color: white;
        padding: 1rem 1.5rem;
        border-radius: 10px;
        margin-bottom: 1.5rem;
        font-size: 1.2rem;
        font-weight: 600;
        box-shadow: 0 4px 15px rgba(68, 114, 196, 0.3);
    }
    
    .table-header {
        background: linear-gradient(135deg, #70AD47 0%, #8bc34a 100%);
        color: white;
        padding: 0.75rem 1rem;
        border-radius: 8px 8px 0 0;
        font-weight: 600;
        display: flex;
    }
    .table-header > div:first-child { flex: 2; }
    .table-header > div:nth-child(2) { flex: 1; text-align: center; }
    .table-header > div:last-child { flex: 4; }
    
    .summary-metric {
        background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
        color: white;
        padding: 1.5rem;
        border-radius: 12px;
        text-align: center;
        box-shadow: 0 8px 25px rgba(102, 126, 234, 0.3);
    }
    .summary-metric h3 {
        margin: 0;
        font-size: 2.5rem;
        font-weight: 700;
    }
    .summary-metric p {
        margin: 0.5rem 0 0 0;
        opacity: 0.9;
    }
    
    .upload-card {
        background: white;
        border: 2px dashed #667eea;
        border-radius: 15px;
        padding: 3rem 2rem;
        text-align: center;
        transition: all 0.3s ease;
    }
    .upload-card:hover {
        border-color: #764ba2;
        background: #f8f9ff;
    }
    </style>
    """, unsafe_allow_html=True)
    
    # ヘッダー
    st.markdown("""
    <div class="kibetu-header">
        <h1>📊 研修医データ 期別リスト作成</h1>
        <p>研修医マスターファイルから各期ごとのリストと集計結果を表示します</p>
    </div>
    """, unsafe_allow_html=True)
    
    # ファイルアップロード
    if "kibetu_result" not in st.session_state or not st.session_state.kibetu_result:
        st.markdown("""
        <div style="
            background: white;
            border: 2px dashed #667eea;
            border-radius: 15px;
            padding: 2rem;
            text-align: center;
            margin-bottom: 1rem;
        ">
            <div style="font-size: 3rem; color: #667eea; margin-bottom: 1rem;">📤</div>
            <h3 style="color: #2d3748; margin-bottom: 0.5rem;">ファイルをアップロード</h3>
            <p style="color: #718096; margin-bottom: 1rem;">研修医マスタ.xlsm または .xlsx ファイルを選択してください</p>
        </div>
        """, unsafe_allow_html=True)
    
    uploaded_file = st.file_uploader(
        "研修医マスタファイルを選択",
        type=["xlsm", "xlsx"],
        help="対応形式: .xlsm, .xlsx（最大50MB）",
        label_visibility="collapsed" if ("kibetu_result" not in st.session_state or not st.session_state.kibetu_result) else "visible"
    )
    
    if uploaded_file is not None:
        st.markdown(f"""
        <div style="
            background: linear-gradient(135deg, #70AD47 0%, #8bc34a 100%);
            color: white;
            padding: 1rem 1.5rem;
            border-radius: 10px;
            margin: 1rem 0;
            display: flex;
            align-items: center;
            gap: 0.75rem;
        ">
            <span style="font-size: 1.5rem;">📁</span>
            <div>
                <div style="font-weight: 600;">{uploaded_file.name}</div>
                <div style="font-size: 0.8rem; opacity: 0.9;">ファイルが選択されました</div>
            </div>
        </div>
        """, unsafe_allow_html=True)
        
        if st.button("🚀 処理を開始", type="primary", use_container_width=True):
            with st.spinner("ファイルを処理しています..."):
                try:
                    import tempfile
                    import os
                    from process_data import process_master_file
                    
                    # 一時ファイルとして保存
                    with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(uploaded_file.name)[1]) as tmp_file:
                        tmp_file.write(uploaded_file.getvalue())
                        tmp_path = tmp_file.name
                    
                    try:
                        # データ処理を実行
                        result = process_master_file(tmp_path)
                        
                        # セッションに結果を保存
                        st.session_state.kibetu_result = result
                        st.session_state.kibetu_filename = uploaded_file.name
                        
                        # localStorageに保存するJavaScript（保存完了後にリロード）
                        result_json = json.dumps(result, ensure_ascii=False, default=str)
                        save_script = f"""
                        <script>
                        (function() {{
                            try {{
                                localStorage.setItem('kibetu_list_result', {json.dumps(result_json)});
                                localStorage.setItem('kibetu_list_filename', {json.dumps(uploaded_file.name)});
                                console.log('期別リストデータをlocalStorageに保存完了');
                                // 保存完了後に少し待ってからリロード
                                setTimeout(function() {{
                                    window.location.reload();
                                }}, 100);
                            }} catch(e) {{
                                console.error('localStorage保存エラー:', e);
                                window.location.reload();
                            }}
                        }})();
                        </script>
                        """
                        st.components.v1.html(save_script, height=0)
                        
                        st.success("✅ 処理が完了しました！データを保存中...")
                    finally:
                        # 一時ファイルを削除
                        if os.path.exists(tmp_path):
                            os.unlink(tmp_path)
                            
                except Exception as e:
                    st.error(f"❌ エラーが発生しました: {str(e)}")
                    import traceback
                    with st.expander("詳細なエラー情報"):
                        st.code(traceback.format_exc())
    
    # 結果の表示
    if "kibetu_result" in st.session_state and st.session_state.kibetu_result:
        result = st.session_state.kibetu_result
        filename = st.session_state.get("kibetu_filename", "unknown.xlsx")
        
        # localStorageにデータを保存（結果表示時に毎回保存して確実に永続化）
        import json
        result_json = json.dumps(result, ensure_ascii=False, default=str)
        save_to_storage_script = f"""
        <script>
        (function() {{
            try {{
                localStorage.setItem('kibetu_list_result', {json.dumps(result_json)});
                localStorage.setItem('kibetu_list_filename', {json.dumps(filename)});
                console.log('期別リストデータをlocalStorageに保存しました:', {json.dumps(filename)});
            }} catch(e) {{
                console.error('localStorage保存エラー:', e);
            }}
        }})();
        </script>
        """
        st.components.v1.html(save_to_storage_script, height=0)
        
        # 新しいファイルをアップロードするボタン
        col_btn1, col_btn2, col_btn3 = st.columns([1, 2, 1])
        with col_btn2:
            if st.button("📂 別のファイルを処理", type="secondary", use_container_width=True):
                del st.session_state.kibetu_result
                if "selected_kibetu_period" in st.session_state:
                    del st.session_state.selected_kibetu_period
                st.rerun()
        
        st.markdown("<br>", unsafe_allow_html=True)
        
        # タブで表示を切り替え
        tab1, tab2 = st.tabs(["📈 集計結果サマリー", "📋 各期のデータ"])
        
        with tab1:
            # 集計結果サマリーテーブル
            st.markdown('<div class="period-title">📈 集計結果サマリー</div>', unsafe_allow_html=True)
            
            summary_data = []
            total_all = 0
            for stats in result.get("summary_statistics", []):
                total = (stats.get("研修中", 0) + 
                        stats.get("沖縄出身_沖縄内_転出・修了", 0) + 
                        stats.get("沖縄出身_沖縄外_転出・修了", 0) +
                        stats.get("沖縄外出身_沖縄内_転出・修了", 0) + 
                        stats.get("沖縄外出身_沖縄外_転出・修了", 0) +
                        stats.get("中断", 0) + stats.get("退職", 0))
                total_all += total
                
                summary_data.append({
                    "期": f"{stats.get('期')}期",
                    "総数": total,
                    "研修中": stats.get("研修中", 0),
                    "沖縄出身→沖縄内": stats.get("沖縄出身_沖縄内_転出・修了", 0),
                    "沖縄出身→沖縄外": stats.get("沖縄出身_沖縄外_転出・修了", 0),
                    "沖縄外出身→沖縄内": stats.get("沖縄外出身_沖縄内_転出・修了", 0),
                    "沖縄外出身→沖縄外": stats.get("沖縄外出身_沖縄外_転出・修了", 0),
                    "中断": stats.get("中断", 0),
                    "退職": stats.get("退職", 0)
                })
            
            if summary_data:
                # サマリーメトリクス
                col_m1, col_m2, col_m3, col_m4 = st.columns(4)
                with col_m1:
                    st.markdown(f"""
                    <div class="summary-metric">
                        <h3>{total_all}</h3>
                        <p>総研修医数</p>
                    </div>
                    """, unsafe_allow_html=True)
                with col_m2:
                    st.markdown(f"""
                    <div class="summary-metric" style="background: linear-gradient(135deg, #70AD47 0%, #8bc34a 100%);">
                        <h3>{len(summary_data)}</h3>
                        <p>期数</p>
                    </div>
                    """, unsafe_allow_html=True)
                with col_m3:
                    avg_per_period = total_all // len(summary_data) if summary_data else 0
                    st.markdown(f"""
                    <div class="summary-metric" style="background: linear-gradient(135deg, #4472C4 0%, #5a8fd4 100%);">
                        <h3>{avg_per_period}</h3>
                        <p>平均人数/期</p>
                    </div>
                    """, unsafe_allow_html=True)
                with col_m4:
                    max_period = max(summary_data, key=lambda x: x["総数"])
                    st.markdown(f"""
                    <div class="summary-metric" style="background: linear-gradient(135deg, #ffc107 0%, #ff9800 100%);">
                        <h3>{max_period["期"]}</h3>
                        <p>最多期 ({max_period["総数"]}名)</p>
                    </div>
                    """, unsafe_allow_html=True)
                
                st.markdown("<br>", unsafe_allow_html=True)
                
                # テーブル
                df_summary = pd.DataFrame(summary_data)
                st.dataframe(df_summary, hide_index=True, use_container_width=True)
                
                # グラフ表示
                st.markdown('<div class="period-title" style="margin-top: 2rem;">📊 各期の総数グラフ</div>', unsafe_allow_html=True)
                chart_data = pd.DataFrame({
                    "期": [d["期"] for d in summary_data],
                    "総数": [d["総数"] for d in summary_data]
                })
                st.bar_chart(chart_data.set_index("期"))
        
        with tab2:
            # 各期のデータ
            st.markdown('<div class="period-title">📋 各期のデータ</div>', unsafe_allow_html=True)
            
            periods = result.get("periods", [])
            if periods:
                # 期タブを横に並べる
                if "selected_kibetu_period" not in st.session_state:
                    st.session_state.selected_kibetu_period = periods[0]["period"]
                _sel = _normalize_kibetu_period(st.session_state.selected_kibetu_period)
                _pnums = [_normalize_kibetu_period(p["period"]) for p in periods]
                if _sel not in _pnums:
                    st.session_state.selected_kibetu_period = periods[0]["period"]
                
                # 期選択ボタン（横並び）
                cols = st.columns(min(len(periods), 13))
                for idx, period in enumerate(periods):
                    with cols[idx % 13]:
                        is_selected = _normalize_kibetu_period(st.session_state.selected_kibetu_period) == _normalize_kibetu_period(period["period"])
                        button_type = "primary" if is_selected else "secondary"
                        _pk = _normalize_kibetu_period(period["period"])
                        if st.button(f"{period['period']}期", key=f"period_btn_{_pk}", type=button_type, use_container_width=True):
                            st.session_state.selected_kibetu_period = _pk
                            st.rerun()
                
                st.markdown("<br>", unsafe_allow_html=True)
                
                # 選択された期のデータを取得
                period_data = next(
                    (
                        p
                        for p in periods
                        if _normalize_kibetu_period(p["period"]) == _normalize_kibetu_period(st.session_state.selected_kibetu_period)
                    ),
                    None,
                )
                
                if period_data:
                    stats = period_data.get("statistics", {})
                    names = period_data.get("names_by_category", {})
                    total = (stats.get("研修中", 0) + 
                            stats.get("沖縄出身_沖縄内_転出・修了", 0) + 
                            stats.get("沖縄出身_沖縄外_転出・修了", 0) +
                            stats.get("沖縄外出身_沖縄内_転出・修了", 0) + 
                            stats.get("沖縄外出身_沖縄外_転出・修了", 0) +
                            stats.get("中断", 0) + stats.get("退職", 0))
                    
                    # カテゴリデータを作成
                    category_data = [
                        {"カテゴリ": "研修中", "人数": stats.get("研修中", 0), "names": names.get("研修中", []), "color": "#667eea"},
                        {"カテゴリ": "沖縄出身 → 沖縄内（転出・修了）", "人数": stats.get("沖縄出身_沖縄内_転出・修了", 0), "names": names.get("沖縄出身_沖縄内_転出・修了", []), "color": "#70AD47"},
                        {"カテゴリ": "沖縄出身 → 沖縄外（転出・修了）", "人数": stats.get("沖縄出身_沖縄外_転出・修了", 0), "names": names.get("沖縄出身_沖縄外_転出・修了", []), "color": "#4472C4"},
                        {"カテゴリ": "沖縄外出身 → 沖縄内（転出・修了）", "人数": stats.get("沖縄外出身_沖縄内_転出・修了", 0), "names": names.get("沖縄外出身_沖縄内_転出・修了", []), "color": "#9370DB"},
                        {"カテゴリ": "沖縄外出身 → 沖縄外（転出・修了）", "人数": stats.get("沖縄外出身_沖縄外_転出・修了", 0), "names": names.get("沖縄外出身_沖縄外_転出・修了", []), "color": "#FF6B6B"},
                        {"カテゴリ": "中断", "人数": stats.get("中断", 0), "names": names.get("中断", []), "color": "#95A5A6"},
                        {"カテゴリ": "退職", "人数": stats.get("退職", 0), "names": names.get("退職", []), "color": "#E74C3C"}
                    ]
                    
                    # モダンなカード形式のタイトル
                    st.markdown(f"""
                    <div style="
                        background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                        color: white;
                        padding: 1.5rem;
                        border-radius: 12px;
                        margin-bottom: 1.5rem;
                        display: flex;
                        justify-content: space-between;
                        align-items: center;
                        box-shadow: 0 8px 25px rgba(102, 126, 234, 0.3);
                    ">
                        <div>
                            <h2 style="margin: 0; font-size: 1.5rem;">{st.session_state.selected_kibetu_period}期 集計結果</h2>
                            <p style="margin: 0.25rem 0 0 0; opacity: 0.9; font-size: 0.9rem;">研修医の進路状況と名前リスト</p>
                        </div>
                        <div style="
                            background: rgba(255,255,255,0.2);
                            padding: 1rem 1.5rem;
                            border-radius: 10px;
                            text-align: center;
                        ">
                            <div style="font-size: 2rem; font-weight: 700;">{total}</div>
                            <div style="font-size: 0.8rem; opacity: 0.9;">総数</div>
                        </div>
                    </div>
                    """, unsafe_allow_html=True)
                    
                    # ヘッダー行
                    st.markdown("""
                    <div class="table-header">
                        <div>カテゴリ</div>
                        <div>人数</div>
                        <div>名前リスト</div>
                    </div>
                    """, unsafe_allow_html=True)
                    
                    # データ行をHTMLで生成
                    rows_html = ""
                    for idx, cat in enumerate(category_data):
                        bg_color = "#f8f9fa" if idx % 2 == 0 else "white"
                        names_text = "、".join(cat["names"]) if cat["names"] else "－"
                        rows_html += f"""
                        <div class="stat-row" style="background: {bg_color}; border-left: 4px solid {cat['color']};">
                            <div class="stat-category">{cat['カテゴリ']}</div>
                            <div class="stat-count">{cat['人数']}名</div>
                            <div class="stat-names">{names_text}</div>
                        </div>
                        """
                    
                    st.markdown(rows_html, unsafe_allow_html=True)
                    
                    # 合計行
                    st.markdown(f"""
                    <div class="total-row" style="display: flex;">
                        <div style="flex: 2; font-weight: 700;">合計</div>
                        <div style="flex: 1; text-align: center; font-weight: 700;">{total}名</div>
                        <div style="flex: 4;"></div>
                    </div>
                    """, unsafe_allow_html=True)
                    
                    st.markdown("<br>", unsafe_allow_html=True)
                    
                    # 詳細データテーブル（折りたたみなし）
                    data_list = period_data.get("data", [])
                    if data_list:
                        df_period = pd.DataFrame(data_list)
                        # 表示する列を選択
                        display_cols = ['年度', '学年', '名前', 'ふりがな', '性別', '専門科', '進路', '動向調査', '本籍', '出身大学']
                        display_cols = [col for col in display_cols if col in df_period.columns]
                        df_display = df_period[display_cols]
                        
                        st.markdown(f"### 📋 {st.session_state.selected_kibetu_period}期 研修医一覧（{len(df_display)}名）")
                        
                        # st.dataframeで表示（高さを自動調整）
                        st.dataframe(
                            df_display,
                            hide_index=True,
                            use_container_width=True,
                            height=(len(df_display) + 1) * 35 + 10
                        )
                    else:
                        st.info("データがありません。")


def show_graduation_list_page():
    """修了式資料ページを表示"""
    st.header("🎓 修了式資料")
    
    # HTMLファイルを読み込む
    import os
    
    # app.pyのディレクトリを基準にパスを解決
    current_dir = os.path.dirname(os.path.abspath(__file__))
    html_file_path = os.path.join(current_dir, "graduation_list", "index.html")
    js_file_path = os.path.join(current_dir, "graduation_list", "js", "app.js")
    
    if not os.path.exists(html_file_path):
        st.error("修了式資料のファイルが見つかりません。")
        return
    
    # HTMLファイルを読み込む
    with open(html_file_path, "r", encoding="utf-8") as f:
        html_content = f.read()
    
    # JSファイルを読み込む
    js_content = ""
    if os.path.exists(js_file_path):
        with open(js_file_path, "r", encoding="utf-8") as f:
            js_content = f.read()
    
    # JSファイルのパスをインラインスクリプトに置き換え
    # データ保持のためのlocalStorage対応コードを追加
    # handleFileUpload関数の後にデータ保存コードを追加
    js_content = js_content.replace(
        'currentData = parsedData;\n        \n        // メイン画面を表示',
        'currentData = parsedData;\n        \n        // データをlocalStorageに保存\n        localStorage.setItem(\'graduation_list_data\', JSON.stringify(currentData));\n        localStorage.setItem(\'graduation_list_filename\', currentFileName);\n        \n        // メイン画面を表示'
    )
    
    # displayMainScreen関数の後にデータ保存コードを追加
    js_content = js_content.replace(
        'displayTotalStats();',
        'displayTotalStats();\n        \n        // データをlocalStorageに保存（念のため）\n        if (currentData && currentFileName) {\n            localStorage.setItem(\'graduation_list_data\', JSON.stringify(currentData));\n            localStorage.setItem(\'graduation_list_filename\', currentFileName);\n        }'
    )
    
    # 初期化時にlocalStorageからデータを復元
    js_content = js_content.replace(
        '// 初期化\ndocument.addEventListener(\'DOMContentLoaded\', () => {\n    initializeUploadScreen();\n    setupEventListeners();\n});',
        '// 初期化\ndocument.addEventListener(\'DOMContentLoaded\', () => {\n    initializeUploadScreen();\n    setupEventListeners();\n    \n    // localStorageからデータを復元\n    try {\n        const savedData = localStorage.getItem(\'graduation_list_data\');\n        const savedFileName = localStorage.getItem(\'graduation_list_filename\');\n        \n        if (savedData && savedFileName) {\n            const parsedData = JSON.parse(savedData);\n            if (parsedData && Object.keys(parsedData).length > 0) {\n                currentData = parsedData;\n                currentFileName = savedFileName;\n                // 少し遅延させてからメイン画面を表示（DOMが完全に読み込まれた後）\n                setTimeout(() => {\n                    displayMainScreen();\n                }, 100);\n            }\n        }\n    } catch (e) {\n        console.error(\'データの復元に失敗しました:\', e);\n    }\n});'
    )
    
    # ファイル変更ボタンでlocalStorageをクリア
    js_content = js_content.replace(
        'document.getElementById(\'changeFileBtn\').addEventListener(\'click\', () => {\n        document.getElementById(\'mainScreen\').classList.add(\'hidden\');\n        document.getElementById(\'uploadScreen\').classList.remove(\'hidden\');\n        document.getElementById(\'fileInput\').value = \'\';\n        document.getElementById(\'errorMessage\').classList.add(\'hidden\');\n    });',
        'document.getElementById(\'changeFileBtn\').addEventListener(\'click\', () => {\n        document.getElementById(\'mainScreen\').classList.add(\'hidden\');\n        document.getElementById(\'uploadScreen\').classList.remove(\'hidden\');\n        document.getElementById(\'fileInput\').value = \'\';\n        document.getElementById(\'errorMessage\').classList.add(\'hidden\');\n        // localStorageはクリアしない（新しいファイルをアップロードした際に上書きされる）\n    });'
    )
    
    html_content = html_content.replace(
        '<script src="js/app.js"></script>',
        f'<script>{js_content}</script>'
    )
    
    # StreamlitコンポーネントでHTMLを表示
    st.components.v1.html(html_content, height=800, scrolling=True)


def show_resident_list_page():
    """研修医一覧（外部サイト）を開く案内を表示"""
    st.header("👥 研修医一覧")

    if st.session_state.selected_user != ADMIN_USER or not st.session_state.admin_authenticated:
        st.warning("このページは管理者のみアクセス可能です。管理者として認証してください。")
        return

    st.markdown(
        "研修医一覧は別サイト（Vercel）で提供しています。"
        "下のボタンをクリックすると、新しいタブで開きます。"
    )
    st.link_button(
        "🔗 研修医一覧を開く",
        RESIDENT_LIST_URL,
        type="primary",
        use_container_width=True,
    )
    st.caption(f"URL: [{RESIDENT_LIST_URL}]({RESIDENT_LIST_URL})")


def show_special_holiday_admin_section(spreadsheet_id: str) -> None:
    """管理者用集計画面：特休日の登録・一覧・削除。"""
    st.subheader("📅 特休日の管理")
    st.caption(
        "特休日は全職員共通の休日扱いです。"
        "カレンダーに表示され、月別出勤日数の集計から除外されます。"
    )

    with st.expander("➕ 特休日を登録", expanded=False):
        col1, col2 = st.columns(2)
        with col1:
            sh_start = st.date_input("開始日", value=date.today(), key="admin_sh_start_date")
        with col2:
            sh_end = st.date_input(
                "終了日",
                value=sh_start,
                min_value=sh_start,
                key="admin_sh_end_date",
                help="複数日にまたがる場合は終了日を指定してください",
            )

        with st.form("admin_special_holiday_form"):
            sh_title = st.text_input("名称", value="特休日", placeholder="例: 特休日、創立記念日")
            sh_description = st.text_area("説明", height=80, placeholder="任意")
            submitted = st.form_submit_button("特休日を登録", type="primary")
            if submitted:
                if sh_end < sh_start:
                    st.error("❌ 終了日は開始日以降を選択してください。")
                elif not str(sh_title).strip():
                    st.warning("名称を入力してください。")
                else:
                    event_data = {
                        "event_id": str(uuid.uuid4()),
                        "start_date": sh_start.strftime("%Y-%m-%d"),
                        "end_date": sh_end.strftime("%Y-%m-%d"),
                        "title": sh_title.strip(),
                        "description": sh_description,
                        "color": SPECIAL_HOLIDAY_DEFAULT_COLOR,
                        "start_time": "",
                        "end_time": "",
                        "event_type": SPECIAL_HOLIDAY_EVENT_TYPE,
                    }
                    if write_event(spreadsheet_id, event_data):
                        st.success("✅ 特休日を登録しました。")
                        st.balloons()
                    else:
                        st.error("❌ 特休日の登録に失敗しました。")

    df_events = read_events(spreadsheet_id)
    if df_events.empty or "event_type" not in df_events.columns:
        st.info("登録されている特休日はありません。")
        return

    special_rows = []
    for _, row in df_events.iterrows():
        if str(row.get("event_type", "")).strip() != SPECIAL_HOLIDAY_EVENT_TYPE:
            continue
        start_raw = row.get("start_date", "")
        end_raw = row.get("end_date", "") or start_raw
        try:
            start_disp = pd.to_datetime(start_raw).strftime("%Y年%m月%d日")
            end_disp = pd.to_datetime(end_raw).strftime("%Y年%m月%d日")
        except Exception:
            start_disp = str(start_raw)
            end_disp = str(end_raw)
        period = start_disp if start_disp == end_disp else f"{start_disp} 〜 {end_disp}"
        special_rows.append({
            "event_id": row.get("event_id", ""),
            "名称": row.get("title", "特休日"),
            "期間": period,
            "説明": row.get("description", ""),
        })

    if not special_rows:
        st.info("登録されている特休日はありません。")
        return

    st.markdown("**登録済み特休日**")
    for item in special_rows:
        event_id = item["event_id"]
        with st.container():
            st.markdown(f"**{item['名称']}** — {item['期間']}")
            if item["説明"]:
                st.caption(str(item["説明"]))
            if st.button("🗑️ 削除", key=f"delete_special_holiday_{event_id}", type="secondary"):
                if delete_event(spreadsheet_id, event_id):
                    st.success("✅ 特休日を削除しました。")
                    st.rerun()
                else:
                    st.error("❌ 削除に失敗しました。")


def show_admin_dashboard_page():
    """管理者用集計ダッシュボードページを表示"""
    st.header("📈 管理者用集計")
    def _render_static_html_table(table_obj):
        """JS依存を避けるため、表をHTMLで直接描画する。"""
        if hasattr(table_obj, "to_html"):
            html_table = table_obj.to_html()
        else:
            html_table = pd.DataFrame(table_obj).to_html(index=False)
        st.markdown(html_table, unsafe_allow_html=True)
    
    if st.session_state.selected_user != ADMIN_USER or not st.session_state.admin_authenticated:
        st.warning("このページは管理者のみアクセス可能です。管理者として認証してください。")
        return
    
    spreadsheet_id = get_spreadsheet_id()
    if not spreadsheet_id:
        st.error("スプレッドシートIDが設定されていません。サイドバーで設定してください。")
        return
    
    # 年度ごとの休暇残日数集計
    st.subheader("📊 年度ごとの休暇残日数")

    # 代休残高サマリー（全職員）
    st.subheader("🔄 代休残高一覧（全職員）")
    st.caption(
        f"集計対象：{COMPENSATORY_LEAVE_EFFECTIVE_DATE.strftime('%Y年%m月%d日')}以降の残業積立・代休取得のみ。"
    )
    try:
        staff_members = get_staff_list()
        balance_rows = []
        for staff in staff_members:
            bal = calculate_compensatory_balance(spreadsheet_id, staff)
            balance_rows.append(
                {
                    "職員名": staff,
                    "残業積立時間（h）": bal["overtime_hours"],
                    "取得済み代休時間（h）": bal["comp_taken_hours"],
                    "残高時間（h）": bal["balance_hours"],
                    "承認待ち残業時間（h）": bal["pending_hours"],
                }
            )

        df_balance = pd.DataFrame(balance_rows)
        if df_balance.empty:
            st.info("代休残高のデータがありません。")
        else:
            _render_static_html_table(style_compensatory_balance_table(df_balance))
    except Exception as e:
        st.error(f"代休残高の計算に失敗しました: {e}")
    
    st.markdown("---")
    show_special_holiday_admin_section(spreadsheet_id)

    # 勤怠ログを取得
    df_logs = read_attendance_logs(spreadsheet_id)
    df_events_for_att = read_events(spreadsheet_id)
    special_holiday_dates = set(_build_special_holiday_dates_from_events(df_events_for_att))

    st.markdown("---")
    st.subheader("📗 月別出勤日数（暦ベース・推定）")
    st.caption(
        "各月について「土曜・日曜・国民祝日（振替含む）」を除いた日のうち、"
        "勤怠ログが **08:30〜17:00 の終日申請（いわゆる one day／1日休み）** になっている日、"
        "および **特休日** をさらに除いた日数です。"
        "時間帯だけの取得はカウントから外しません。打刻のない日も含め、この表は出勤実績ではなく規定出勤可能日ベースです。"
    )
    att_year_now = calculate_fiscal_year(date.today())
    att_year_opts = list(range(att_year_now - 2, att_year_now + 3))
    _default_cal_year = date.today().year
    _att_year_index = (
        att_year_opts.index(_default_cal_year)
        if _default_cal_year in att_year_opts
        else min(2, len(att_year_opts) - 1)
    )
    admin_att_calendar_year = st.selectbox(
        "集計する暦年",
        options=att_year_opts,
        index=_att_year_index,
        key="admin_dashboard_att_calendar_year",
    )
    leave_by_staff = build_staff_full_day_leave_dates_from_logs(df_logs)
    staff_for_attendance = get_staff_list()
    att_rows = []
    for staff in staff_for_attendance:
        fld = leave_by_staff.get(str(staff).strip(), set())
        row = {"職員名": staff}
        ysum = 0
        for m in range(1, 13):
            n = _count_presumed_attendance_days_in_month(
                admin_att_calendar_year, m, fld, special_holiday_dates
            )
            row[f"{m}月"] = n
            ysum += n
        row["年間計"] = ysum
        att_rows.append(row)

    df_att_days = pd.DataFrame(att_rows)
    month_cols = [f"{m}月" for m in range(1, 13)]
    if not df_att_days.empty:
        _render_static_html_table(df_att_days[["職員名"] + month_cols + ["年間計"]].reset_index(drop=True))

    with st.expander("各月の営業日数（同一の土日・祝除き定義・職員共通）"):
        wd_table = []
        for m in range(1, 13):
            workdays = japanese_business_calendar_dates_in_month(admin_att_calendar_year, m)
            sh_in_month = workdays & special_holiday_dates
            wd_table.append({
                "月": f"{m}月",
                "営業日数（日）": len(workdays),
                "特休日数（日）": len(sh_in_month),
                "出勤可能日数（日）": len(workdays) - len(sh_in_month),
            })
        _render_static_html_table(pd.DataFrame(wd_table).reset_index(drop=True))

    if not df_att_days.empty:
        csv_att = df_att_days[["職員名"] + month_cols + ["年間計"]].to_csv(index=False)
        st.download_button(
            label="📥 月別出勤日数をCSVダウンロード",
            data=csv_att.encode("shift_jis", errors="replace"),
            file_name=f"月別出勤日数_{admin_att_calendar_year}年.csv",
            mime="text/csv",
            key=f"download_att_days_{admin_att_calendar_year}",
        )

    # 職員別・月別の取得状況
    st.markdown("---")
    st.subheader("📋 職員別・月別の取得状況")
    st.caption(
        "勤務日数は上の「月別出勤日数」と同じ定義です。"
        "休暇は種別ごとに、その月の取得時間の合計を表示しています。"
        "表示は「1D3h」（1日と3時間、8時間＝1D）の形です。"
    )
    staff_month_year = st.selectbox(
        "集計する暦年",
        options=att_year_opts,
        index=_att_year_index,
        key="admin_staff_month_calendar_year",
    )
    staff_month_view = st.radio(
        "表示の切り替え",
        options=["月別", "職員別"],
        horizontal=True,
        key="admin_staff_month_view",
    )

    def _fmt_staff_month_days(v) -> str:
        """時間の合計を「1D3h」形式（8時間＝1D）で表示。0 は "0"。"""
        total = round(float(v), 2)
        if total <= 0:
            return "0"
        days = int(total // 8)
        rest = round(total - days * 8, 2)
        parts = []
        if days:
            parts.append(f"{days}D")
        if rest:
            parts.append(f"{rest:g}h")
        return "".join(parts)

    def _render_staff_month_table(df_part: pd.DataFrame, label_col: str, total_label: str) -> None:
        """集計表に合計行を付けて描画する。"""
        total_row = {label_col: total_label}
        for col in STAFF_MONTHLY_VALUE_COLUMNS:
            total_row[col] = df_part[col].sum()
        df_view = pd.concat([df_part, pd.DataFrame([total_row])], ignore_index=True)
        df_view["勤務日数"] = df_view["勤務日数"].astype(int)
        for col in STAFF_MONTHLY_LEAVE_COLUMNS:
            df_view[col] = df_view[col].map(_fmt_staff_month_days)
        _render_static_html_table(df_view[[label_col] + STAFF_MONTHLY_VALUE_COLUMNS])

    if not staff_for_attendance:
        st.info("職員が登録されていないため、表示できるデータがありません。")
    else:
        if df_logs.empty:
            st.info("勤怠ログがまだ登録されていないため、休暇の列はすべて 0 になります。")
        df_staff_month = build_staff_monthly_summary(
            df_logs,
            staff_month_year,
            staff_for_attendance,
            leave_by_staff,
            special_holiday_dates,
        )
        if staff_month_view == "月別":
            staff_month_selected_month = st.selectbox(
                "月",
                options=list(range(1, 13)),
                index=date.today().month - 1,
                format_func=lambda m: f"{m}月",
                key="admin_staff_month_month",
            )
            df_part = df_staff_month[df_staff_month["月"] == staff_month_selected_month]
            _render_staff_month_table(df_part.drop(columns=["月"]), "職員名", "合計")
        else:
            staff_month_selected_staff = st.selectbox(
                "職員",
                options=staff_for_attendance,
                key="admin_staff_month_staff",
            )
            df_part = df_staff_month[df_staff_month["職員名"] == staff_month_selected_staff].copy()
            df_part["月"] = df_part["月"].map(lambda m: f"{m}月")
            _render_staff_month_table(df_part.drop(columns=["職員名"]), "月", "年間計")

    if df_logs.empty:
        st.info("勤怠ログがまだ登録されていません。")
    else:
        # 年度の選択
        current_year = date.today().year
        fiscal_year = calculate_fiscal_year(date.today())
        year_options = list(range(fiscal_year - 2, fiscal_year + 2))
        selected_year = st.selectbox("表示する年度を選択", year_options, index=year_options.index(fiscal_year))
        
        # 月別フィルターの選択
        month_options = ["年間"] + [f"{m}月" for m in range(1, 13)]
        selected_month_filter = st.selectbox("表示期間を選択", month_options, key="month_filter")
        
        # 選択された年度のデータをフィルタリング
        # 日付から年度を再計算（スプレッドシートのfiscal_year列は使わない）
        df_logs["date"] = pd.to_datetime(df_logs["date"], errors="coerce")
        df_logs["calculated_fiscal_year"] = df_logs["date"].apply(lambda x: calculate_fiscal_year(x.date()) if pd.notna(x) else None)
        df_year_full = df_logs[df_logs["calculated_fiscal_year"] == selected_year].copy()
        
        # 月別フィルターが選択されている場合、該当月のデータのみを抽出（表示用）
        df_year = df_year_full.copy()
        if selected_month_filter != "年間":
            selected_month_num = int(selected_month_filter.replace("月", ""))
            df_year["month"] = df_year["date"].dt.month
            df_year = df_year[df_year["month"] == selected_month_num]
        
        if df_year_full.empty:
            st.warning(f"{selected_year}年度のデータがありません。")
        elif selected_month_filter != "年間" and df_year.empty:
            st.warning(f"{selected_year}年度の{selected_month_filter}のデータがありません。")
        else:
            # 職員ごと、休暇種別ごとに集計（表示期間の使用日数）
            df_year["day_equivalent"] = pd.to_numeric(df_year["day_equivalent"], errors="coerce")
            
            # 年間の使用日数も計算（残日数計算用）
            df_year_full["day_equivalent"] = pd.to_numeric(df_year_full["day_equivalent"], errors="coerce")
            
            # 集計用のデータフレームを作成
            summary_data = []
            
            STAFF_MEMBERS = get_staff_list()
            
            for staff in STAFF_MEMBERS:
                # 表示期間の使用日数
                staff_data = df_year[df_year["staff_name"] == staff]
                
                # 年間の使用日数（残日数計算用）
                staff_data_full = df_year_full[df_year_full["staff_name"] == staff]
                
                # 各休暇種別ごとに使用日数を集計
                row_data = {"職員名": staff}
                
                for leave_type in LEAVE_TYPES:
                    # 表示期間の使用日数
                    type_data = staff_data[staff_data["type"] == leave_type]
                    used_days = type_data["day_equivalent"].sum() if not type_data.empty else 0
                    row_data[f"{leave_type}_使用"] = round(used_days, 1)
                
                summary_data.append(row_data)
            
            # DataFrameに変換
            df_summary = pd.DataFrame(summary_data)
            
            # 付与日数の設定（カスタマイズ可能）
            st.markdown("---")
            st.markdown("#### 💼 付与日数の設定")
            
            # デフォルト値の設定
            default_totals = {
                "年休": 20,
                "夏休み": 5,
                "代休": 0,
                "病休": 0,
                "盆休": 0,
                "忌引き": 0,
                "その他": 0
            }
            
            # 各休暇種類の付与日数を設定（動的に生成）
            leave_totals = {}
            num_cols = min(3, len(LEAVE_TYPES))
            cols = st.columns(num_cols)
            
            for idx, leave_type in enumerate(LEAVE_TYPES):
                col_idx = idx % num_cols
                with cols[col_idx]:
                    default_val = default_totals.get(leave_type, 0)
                    help_text = "代休・病休・盆休・忌引き・その他は取得した分だけカウント（付与なし）" if leave_type in ["代休", "病休", "盆休", "忌引き", "その他"] else None
                    leave_totals[leave_type] = st.number_input(
                        f"{leave_type}（日）", 
                        min_value=0, 
                        max_value=40, 
                        value=default_val, 
                        step=1,
                        help=help_text,
                        key=f"leave_total_{leave_type}"
                    )
            
            # 残日数を計算（年間の使用日数から計算）
            for leave_type in LEAVE_TYPES:
                total = leave_totals.get(leave_type, 0)
                if total > 0:
                    # 年間の使用日数を計算
                    annual_used = []
                    for staff in STAFF_MEMBERS:
                        staff_data_full = df_year_full[df_year_full["staff_name"] == staff]
                        type_data_full = staff_data_full[staff_data_full["type"] == leave_type]
                        used_days_full = type_data_full["day_equivalent"].sum() if not type_data_full.empty else 0
                        annual_used.append(round(total - used_days_full, 1))
                    df_summary[f"{leave_type}_残"] = annual_used
                else:
                    df_summary[f"{leave_type}_残"] = "-"
            
            # 表示用に列を整形
            display_columns = ["職員名"]
            for leave_type in LEAVE_TYPES:
                display_columns.extend([f"{leave_type}_使用", f"{leave_type}_残"])
            
            df_display = df_summary[display_columns]
            
            # 表を表示
            st.markdown("---")
            # タイトルを月別フィルターに応じて変更
            if selected_month_filter == "年間":
                title_text = f"#### 📅 {selected_year}年度の休暇状況"
            else:
                title_text = f"#### 📅 {selected_year}年度 {selected_month_filter}の休暇状況"
            st.markdown(title_text)
            _render_static_html_table(df_display.reset_index(drop=True))
            
            # ダウンロードボタン（残の列を省いたCSV）
            # 使用日数のみの列を作成
            download_columns = ["職員名"]
            for leave_type in LEAVE_TYPES:
                download_columns.append(f"{leave_type}_使用")
            
            df_download = df_summary[download_columns]
            
            # CSVに変換（Shift-JISでエンコードして文字化けを防ぐ）
            # to_csvのencodingパラメータは出力ファイルのエンコーディングを指定するが、
            # 文字列として返されるため、バイト列に変換する必要がある
            csv_string = df_download.to_csv(index=False)
            csv_bytes = csv_string.encode('shift_jis')
            
            # ファイル名を生成
            if selected_month_filter == "年間":
                filename = f"{selected_year}年度の休暇状況_使用日数.csv"
            else:
                filename = f"{selected_year}年度_{selected_month_filter}の休暇状況_使用日数.csv"
            
            st.download_button(
                label="📥 CSVダウンロード（使用日数のみ）",
                data=csv_bytes,
                file_name=filename,
                mime="text/csv; charset=shift_jis",
                key=f"download_leave_status_{selected_year}_{selected_month_filter}"
            )
            
            # 注意事項
            st.info("""
            **💡 集計について**  
            - 使用日数は `day_equivalent`（日数換算）の合計です
            - 取り消し・再登録された休暇は、現在登録されているデータのみを集計します
            - 各休暇種類の「残」は、付与日数を設定した場合のみ表示されます
            - 代休・病休・盆休・忌引き・その他は通常、付与日数なしで使用日数のみを集計します
            """)
            
            # 月別集計（常に年間データを使用）
            st.markdown("---")
            st.subheader("📅 月別の使用状況")
            
            # 休暇種別の選択（ラジオボタン）
            selected_leave_type = st.radio("休暇種別を選択", LEAVE_TYPES, key="monthly_leave_type", horizontal=True)
            
            # 日付をdatetime型に変換（年間データを使用）
            df_year_full["date"] = pd.to_datetime(df_year_full["date"], errors="coerce")
            df_year_full["month"] = df_year_full["date"].dt.month
            
            # 選択された休暇種別でフィルタリング（年間データから）
            df_type = df_year_full[df_year_full["type"] == selected_leave_type]
            
            if df_type.empty:
                st.warning(f"{selected_year}年度に{selected_leave_type}の使用実績がありません。")
            else:
                # 職員×月のピボットテーブルを作成
                monthly_summary = []
                
                STAFF_MEMBERS = get_staff_list()
                
                for staff in STAFF_MEMBERS:
                    row = {"職員名": staff}
                    staff_data = df_type[df_type["staff_name"] == staff]
                    
                    # 年度の月範囲（1月〜12月）
                    for month in range(1, 13):  # 1-12月
                        month_data = staff_data[staff_data["month"] == month]
                        used = month_data["day_equivalent"].sum() if not month_data.empty else 0
                        row[f"{month}月"] = round(used, 1) if used > 0 else "-"
                    
                    # 合計
                    total = staff_data["day_equivalent"].sum()
                    row["合計"] = round(total, 1)
                    
                    monthly_summary.append(row)
                
                # DataFrameに変換
                df_monthly = pd.DataFrame(monthly_summary)
                
                # 月の順序を設定（1月〜12月）
                month_columns = ["職員名"] + [f"{m}月" for m in range(1, 13)] + ["合計"]
                df_monthly = df_monthly[month_columns]
                
                # 表を表示
                st.markdown(f"#### {selected_leave_type}の月別使用状況（{selected_year}年度）")
                _render_static_html_table(df_monthly.reset_index(drop=True))
                
                # 可視化（オプション）
                with st.expander("📊 グラフで表示"):
                    # 合計が0より大きい職員のみ抽出
                    df_chart = df_monthly[df_monthly["合計"] != 0].copy()
                    
                    if not df_chart.empty:
                        # 月別の列を抽出
                        month_cols = [col for col in df_chart.columns if "月" in col and col != "合計"]
                        
                        # データを整形（"-"を0に変換）
                        for col in month_cols:
                            # まず文字列型に統一してから置換
                            df_chart[col] = df_chart[col].astype(str).replace("-", "0")
                            # 数値型に変換
                            df_chart[col] = pd.to_numeric(df_chart[col], errors="coerce").fillna(0).astype(float)
                        
                        # 横棒グラフで表示
                        st.bar_chart(df_chart.set_index("職員名")[month_cols].T)
                    else:
                        st.info("表示するデータがありません。")
    
    # 一括削除機能
    st.markdown("---")
    st.subheader("🗑️ データ管理")
    
    col1, col2, col3 = st.columns(3)
    
    with col1:
        st.markdown("#### 勤怠ログの一括削除")
        df_logs = read_attendance_logs(spreadsheet_id)
        if not df_logs.empty:
            st.warning(f"⚠️ 現在 {len(df_logs)} 件の勤怠ログが登録されています。")
            if st.button("🗑️ すべての勤怠ログを削除", type="primary"):
                if delete_all_attendance_logs(spreadsheet_id):
                    st.success("✅ すべての勤怠ログを削除しました。")
                    st.rerun()
                else:
                    st.error("❌ 削除に失敗しました。")
        else:
            st.info("勤怠ログは登録されていません。")
    
    with col2:
        st.markdown("#### イベントの一括削除")
        df_events = read_events(spreadsheet_id)
        if not df_events.empty:
            st.warning(f"⚠️ 現在 {len(df_events)} 件のイベントが登録されています。")
            if st.button("🗑️ すべてのイベントを削除", type="primary"):
                if delete_all_events(spreadsheet_id):
                    st.success("✅ すべてのイベントを削除しました。")
                    st.rerun()
                else:
                    st.error("❌ 削除に失敗しました。")
        else:
            st.info("イベントは登録されていません。")
    
    with col3:
        st.markdown("#### 掲示板の一括削除")
        df_bulletin = read_bulletin_board(spreadsheet_id)
        if not df_bulletin.empty:
            st.warning(f"⚠️ 現在 {len(df_bulletin)} 件の投稿があります。")
            if st.button("🗑️ すべての投稿を削除", type="primary"):
                if delete_all_bulletin_posts(spreadsheet_id):
                    st.success("✅ すべての投稿を削除しました。")
                    st.rerun()
                else:
                    st.error("❌ 削除に失敗しました。")
        else:
            st.info("投稿はありません。")
    
    # 職員管理
    st.markdown("---")
    st.subheader("👥 職員管理")
    
    # 職員一覧を表示
    df_staff = read_staff(spreadsheet_id)
    
    tab1, tab2 = st.tabs(["職員一覧", "職員登録"])
    
    with tab1:
        if df_staff.empty:
            st.info("職員が登録されていません。")
        else:
            st.markdown("#### 登録済み職員一覧")
            
            # 職員ごとにカードを表示
            for idx, row in df_staff.iterrows():
                with st.expander(f"👤 {row['name']} (ID: {row['staff_id']})"):
                    col1, col2 = st.columns([3, 1])
                    
                    with col1:
                        st.write(f"**職員ID**: {row['staff_id']}")
                        st.write(f"**名前**: {row['name']}")
                        st.write(f"**パスワード**: {'●' * len(str(row['password']))}")
                    
                    with col2:
                        if st.button("🗑️ 削除", key=f"del_staff_{row['staff_id']}"):
                            if delete_staff(spreadsheet_id, row['staff_id']):
                                st.success("✅ 職員を削除しました。")
                                st.rerun()
                            else:
                                st.error("❌ 削除に失敗しました。")
    
    with tab2:
        st.markdown("#### 新規職員登録")
        
        with st.form("staff_registration_form"):
            col1, col2 = st.columns(2)
            
            with col1:
                new_staff_id = st.text_input("職員ID", placeholder="例: staff001")
                new_staff_name = st.text_input("職員名", placeholder="例: 田中太郎")
            
            with col2:
                new_staff_password = st.text_input("パスワード", type="password", placeholder="パスワードを入力")
                new_staff_password_confirm = st.text_input("パスワード（確認）", type="password", placeholder="もう一度入力")
            
            submitted = st.form_submit_button("➕ 職員を登録", type="primary")
            
            if submitted:
                # 入力チェック
                if not new_staff_id or not new_staff_name or not new_staff_password:
                    st.error("❌ すべての項目を入力してください。")
                elif new_staff_password != new_staff_password_confirm:
                    st.error("❌ パスワードが一致しません。")
                elif not df_staff.empty and new_staff_id in df_staff["staff_id"].values:
                    st.error("❌ この職員IDは既に登録されています。")
                elif not df_staff.empty and new_staff_name in df_staff["name"].values:
                    st.error("❌ この職員名は既に登録されています。")
                else:
                    # 職員を登録
                    staff_data = {
                        "staff_id": new_staff_id,
                        "name": new_staff_name,
                        "password": new_staff_password
                    }
                    
                    if write_staff(spreadsheet_id, staff_data):
                        st.success("✅ 職員を登録しました。")
                        st.info("💡 サイドバーのユーザー選択に反映されます。ページを再読み込みしてください。")
                        st.rerun()
                    else:
                        st.error("❌ 登録に失敗しました。")
    
    st.markdown("---")
    
    # 勤怠ログ一覧
    st.markdown("---")


def main():
    """メイン関数"""
    # サイドバー
    with st.sidebar:
        st.title("📅 ハワイ大学")
        
        # ユーザー選択（先に表示）
        st.subheader("ユーザー選択")
        STAFF_MEMBERS = get_staff_list()
        user_options = STAFF_MEMBERS + [ADMIN_USER]

        # API 一時失敗等でリストに無くても、選択中・ログイン中ユーザーは維持
        current_user = st.session_state.selected_user
        if current_user and current_user not in user_options:
            user_options = [current_user] + user_options

        if st.session_state.selected_user is None:
            st.session_state.selected_user = user_options[0]

        if "sidebar_user_select" not in st.session_state:
            initial = st.session_state.selected_user
            st.session_state.sidebar_user_select = (
                initial if initial in user_options else user_options[0]
            )
            st.session_state.selected_user = st.session_state.sidebar_user_select

        st.selectbox(
            "ユーザーを選択",
            user_options,
            key="sidebar_user_select",
            on_change=_on_sidebar_user_changed,
        )
        st.session_state.selected_user = st.session_state.sidebar_user_select
        
        if st.session_state.selected_user:
            st.info(f"現在のユーザー: **{st.session_state.selected_user}**")
        
        # 職員認証チェック（管理者以外の場合）
        if (st.session_state.selected_user and 
            st.session_state.selected_user != ADMIN_USER and 
            not st.session_state.staff_authenticated):
            
            st.markdown("---")
            st.subheader("🔐 職員認証")
            
            # スプレッドシートから職員データを取得
            spreadsheet_id = get_spreadsheet_id()
            if spreadsheet_id:
                df_staff = read_staff(spreadsheet_id)
                
                # DataFrameが空でない、かつnameカラムが存在するかチェック
                if not df_staff.empty and "name" in df_staff.columns:
                    # 選択された職員のデータを取得
                    staff_row = df_staff[df_staff["name"] == st.session_state.selected_user]
                    
                    if not staff_row.empty:
                        staff_id = st.text_input(
                            "職員ID",
                            placeholder="職員IDを入力",
                            help="管理者から発行された職員IDを入力してください"
                        )
                        staff_password = st.text_input(
                            "パスワード",
                            type="password",
                            placeholder="パスワードを入力",
                            help="管理者から発行されたパスワードを入力してください"
                        )
                        
                        if st.button("ログイン", type="primary", key="staff_login"):
                            correct_id = str(staff_row.iloc[0]["staff_id"]).strip()
                            correct_password = str(staff_row.iloc[0]["password"]).strip()
                            
                            # 入力値もトリミング
                            staff_id = staff_id.strip() if staff_id else ""
                            staff_password = staff_password.strip() if staff_password else ""
                            
                            if staff_id == correct_id and staff_password == correct_password:
                                _mark_user_authenticated(
                                    st.session_state.selected_user,
                                    is_admin=False,
                                    staff_id=staff_id,
                                )
                                st.success("✅ 認証成功")
                                st.rerun()
                            else:
                                st.error("❌ 職員IDまたはパスワードが正しくありません")
                                if staff_id != correct_id:
                                    st.warning("💡 職員IDが一致しません")
                                if staff_password != correct_password:
                                    st.warning("💡 パスワードが一致しません")
                    else:
                        st.warning("⚠️ この職員は未登録です。管理者に登録を依頼してください。")
                        # 未登録の場合は認証なしで使用可能
                        st.info("💡 職員が未登録の場合は、そのまま利用できます。")
                        if st.button("認証なしで続行", type="secondary"):
                            _mark_user_authenticated(st.session_state.selected_user, is_admin=False)
                            st.rerun()
                else:
                    # staffシートが空または存在しない場合
                    st.warning("⚠️ 職員データベースが未設定です。")
                    st.info("""
                    💡 **初回セットアップ**
                    
                    1. 管理者でログイン
                    2. 管理ダッシュボード → 職員管理で職員を登録
                    
                    または、認証なしで続行できます。
                    """)
                    if st.button("認証なしで続行", type="secondary", key="no_data_continue"):
                        _mark_user_authenticated(st.session_state.selected_user, is_admin=False)
                        st.rerun()
            else:
                st.warning("⚠️ スプレッドシートIDが設定されていません。")
                if st.button("認証なしで続行", type="secondary", key="no_sheet_continue"):
                    _mark_user_authenticated(st.session_state.selected_user, is_admin=False)
                    st.rerun()
        
        # 管理者認証チェック
        if st.session_state.selected_user == ADMIN_USER and not st.session_state.admin_authenticated:
            st.markdown("---")
            st.subheader("🔐 管理者認証")
            admin_password = st.text_input(
                "管理者パスワード",
                type="password",
                help="管理者機能にアクセスするにはパスワードが必要です"
            )
            
            # パスワードの取得（secrets.tomlから）
            correct_password = ""
            try:
                if "admin_password" in st.secrets:
                    correct_password = st.secrets["admin_password"]
            except:
                pass
            
            # secrets.tomlから直接読み込む（フォールバック）
            if not correct_password:
                try:
                    import tomllib
                    import os
                    secrets_path = os.path.join(".streamlit", "secrets.toml")
                    if os.path.exists(secrets_path):
                        with open(secrets_path, "rb") as f:
                            secrets_data = tomllib.load(f)
                            correct_password = secrets_data.get("admin_password", "")
                            if not correct_password and "gcp_service_account" in secrets_data:
                                gcp_data = secrets_data["gcp_service_account"]
                                if isinstance(gcp_data, dict) and "admin_password" in gcp_data:
                                    correct_password = gcp_data["admin_password"]
                except:
                    pass
            
            # デフォルトパスワード（secrets.tomlに設定されていない場合）
            if not correct_password:
                correct_password = "admin123"  # デフォルトパスワード（変更推奨）
                st.warning("⚠️ デフォルトパスワードが使用されています。secrets.tomlにadmin_passwordを設定してください。")
            
            if st.button("認証", type="primary"):
                if admin_password == correct_password:
                    _mark_user_authenticated(ADMIN_USER, is_admin=True)
                    st.success("✅ 認証成功")
                    st.rerun()
                else:
                    st.error("❌ パスワードが正しくありません")
        
        st.markdown("---")
        
        # スプレッドシートID設定（管理者のみ表示、認証済みの場合のみ）
        if st.session_state.selected_user == ADMIN_USER and st.session_state.admin_authenticated:
            st.subheader("設定（管理者専用）")
            overtime_hidden = is_overtime_menu_hidden()
            toggle_label = "👁️ 残業・代休管理を再表示" if overtime_hidden else "🙈 残業・代休管理を非表示"
            if st.button(toggle_label, use_container_width=True):
                set_overtime_menu_hidden(not overtime_hidden)
                st.rerun()
            st.caption(
                "現在の状態: "
                + ("非表示（職員メニューから隠す）" if overtime_hidden else "表示中")
            )
            st.markdown("---")
            # デフォルト値の取得
            default_id = ""
            try:
                if "spreadsheet_id" in st.secrets:
                    default_id = st.secrets["spreadsheet_id"]
            except:
                pass
            
            # secrets.tomlから直接読み込む（フォールバック）
            if not default_id:
                try:
                    import tomllib
                    import os
                    secrets_path = os.path.join(".streamlit", "secrets.toml")
                    if os.path.exists(secrets_path):
                        with open(secrets_path, "rb") as f:
                            secrets_data = tomllib.load(f)
                            default_id = secrets_data.get("spreadsheet_id", "")
                            if not default_id and "gcp_service_account" in secrets_data:
                                gcp_data = secrets_data["gcp_service_account"]
                                if isinstance(gcp_data, dict) and "spreadsheet_id" in gcp_data:
                                    default_id = gcp_data["spreadsheet_id"]
                except:
                    pass
            
            # セッション状態が空でデフォルト値がある場合、セッション状態を更新
            if not st.session_state.spreadsheet_id and default_id:
                st.session_state.spreadsheet_id = default_id
            
            # 現在のID（セッション状態またはデフォルト値）
            current_id = st.session_state.spreadsheet_id or default_id
            
            # デフォルト値が設定されている場合の表示
            if default_id:
                if current_id == default_id:
                    st.success(f"✅ スプレッドシートID: 設定済み（デフォルト値）")
                    with st.expander("🔧 IDを変更する", expanded=False):
                        spreadsheet_id = st.text_input(
                            "GoogleスプレッドシートID",
                            value=current_id,
                            key="spreadsheet_id_input",
                            help="スプレッドシートのURLから取得できます（例: https://docs.google.com/spreadsheets/d/[ID]/edit）"
                        )
                        if spreadsheet_id != current_id:
                            st.session_state.spreadsheet_id = spreadsheet_id
                            st.rerun()
                else:
                    st.info(f"📝 カスタムIDが設定されています")
                    spreadsheet_id = st.text_input(
                        "GoogleスプレッドシートID",
                        value=current_id,
                        help="スプレッドシートのURLから取得できます（例: https://docs.google.com/spreadsheets/d/[ID]/edit）"
                    )
                    if spreadsheet_id != st.session_state.spreadsheet_id:
                        st.session_state.spreadsheet_id = spreadsheet_id
                        st.rerun()
                    # デフォルト値に戻すボタン
                    if st.button("🔄 デフォルト値に戻す"):
                        st.session_state.spreadsheet_id = ""
                        st.rerun()
            else:
                # デフォルト値が設定されていない場合
                spreadsheet_id = st.text_input(
                    "GoogleスプレッドシートID",
                    value=st.session_state.spreadsheet_id,
                    help="スプレッドシートのURLから取得できます（例: https://docs.google.com/spreadsheets/d/[ID]/edit）\nデフォルト値は secrets.toml で設定できます。"
                )
                if spreadsheet_id != st.session_state.spreadsheet_id:
                    st.session_state.spreadsheet_id = spreadsheet_id
                    st.rerun()
            
            st.markdown("---")
        
        # ナビゲーションメニュー
        st.subheader("メニュー")
        menu_options = [
            "🗓 カレンダー",
            "📝 休暇申請",
            "📅 イベント",
            "📋 掲示板"
        ]
        if not is_overtime_menu_hidden():
            menu_options.insert(2, "⏰ 残業・代休管理")
        
        # 管理者の場合のみ管理者向けメニューを追加（認証済みの場合のみ）
        if st.session_state.selected_user == ADMIN_USER and st.session_state.admin_authenticated:
            menu_options.append("📈 管理者用集計")
            menu_options.append("🎓 修了式資料")
            menu_options.append("📊 期別リスト")
            menu_options.append("👥 研修医一覧")
        
        selected_menu = st.radio("ページを選択", menu_options)
    
    # メインコンテンツ
    # 認証チェック（管理者または認証済み職員のみアクセス可能）
    user_authenticated = (
        (st.session_state.selected_user == ADMIN_USER and st.session_state.admin_authenticated) or
        (st.session_state.selected_user != ADMIN_USER and st.session_state.staff_authenticated)
    )
    
    if not user_authenticated:
        st.info("🔐 サイドバーからログインしてください。")
        st.markdown("---")
        st.markdown("""
        ### 📋 使い方
        
        1. **サイドバー**でユーザーを選択
        2. **職員ID**と**パスワード**を入力してログイン
        3. ログイン後、各機能をご利用いただけます
        
        ### 👥 職員の方へ
        - 職員ID とパスワードは管理者から発行されます
        - 未登録の場合は、管理者に登録を依頼してください
        
        ### 👤 管理者の方へ
        - 管理者パスワードを入力して認証してください
        - 認証後、職員の登録・管理が可能です
        """)
    else:
        render_queued_balloons()
        if selected_menu == "🗓 カレンダー":
            show_calendar_page()
        elif selected_menu == "📝 休暇申請":
            show_leave_application_page()
        elif selected_menu == "⏰ 残業・代休管理":
            show_overtime_compensation_page()
        elif selected_menu == "📅 イベント":
            show_events_page()
        elif selected_menu == "📋 掲示板":
            show_bulletin_board_page()
        elif selected_menu == "📈 管理者用集計":
            show_admin_dashboard_page()
        elif selected_menu == "🎓 修了式資料":
            show_graduation_list_page()
        elif selected_menu == "📊 期別リスト":
            show_kibetu_list_page()
        elif selected_menu == "👥 研修医一覧":
            show_resident_list_page()


main()
