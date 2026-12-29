//! Driven by scripts/ui_regression.py in a new process and data directory.
//! Test builds use tests/ui_provider.py exclusively. No production login is possible.
use super::*;
use chrono::Datelike;
use i_slint_backend_testing::{ElementHandle, TestingBackend, TestingBackendOptions};
use slint::{
    Model,
    platform::{PointerEventButton, WindowEvent},
};
use std::{
    fs,
    time::{Duration, Instant},
};

async fn tick() {
    delay(20).await;
}

async fn delay(ms: u64) {
    let (tx, rx) = tokio::sync::oneshot::channel();
    slint::Timer::single_shot(Duration::from_millis(ms), move || {
        let _ = tx.send(());
    });
    rx.await.unwrap();
}

async fn ready(w: &Orchard) {
    let started = Instant::now();
    while w.get_busy() || (w.get_syncing() && !w.get_challenge_ready()) || w.get_ai_waiting() {
        assert!(
            started.elapsed() < Duration::from_secs(15),
            "operation timed out"
        );
        tick().await;
    }
    tick().await;
}

fn capture(w: &Orchard, name: &str) {
    let path = PathBuf::from(std::env::var_os("LOCALAPPDATA").unwrap());
    let image = w.window().take_snapshot().unwrap();
    let file = path.join(format!("{name}-{}x{}.rgba", image.width(), image.height()));
    fs::write(file, image.as_bytes()).unwrap();
}

async fn settle_glass(w: &Orchard) {
    let start = Instant::now();
    while w.get_frosted().size().width == 0 {
        assert!(
            start.elapsed() < Duration::from_secs(5),
            "missing blurred background"
        );
        tick().await;
    }
    tick().await;
}

async fn press(w: &Orchard, label: &str) {
    let elem = ElementHandle::find_by_accessible_label(w, label)
        .filter(|e| e.accessible_enabled() != Some(false) && e.size().width > 0.)
        .max_by_key(|e| {
            e.accessible_role() == Some(i_slint_backend_testing::AccessibleRole::Button)
        })
        .unwrap_or_else(|| {
            panic!(
                "missing {label}, dialog={}, error={}",
                w.get_dialog(),
                w.get_error()
            )
        });
    elem.single_click(PointerEventButton::Left).await;
}

// Exercise the sidebar while the offline transport is held. click() normally
// waits for all requests, so use press() to prove navigation is independent.
async fn sidebar_during_sync(w: &Orchard, writing: bool) {
    let query = w.get_query();
    let filter = w.get_filter();
    press(w, "打开提醒事项").await;
    delay(240).await;
    press(w, "手机提醒").await;
    tick().await;
    assert_eq!(w.get_dialog(), 11);
    if writing {
        assert!(!w.get_mutable_entry() && w.get_entry_note().contains("写入"));
    }
    press(w, "月历").await;
    delay(240).await;
    assert!(w.get_syncing() && w.get_writing() == writing);
    assert!(!w.get_tasks() && w.get_dialog() == 0 && w.get_active_row() == -1);
    assert_eq!(w.get_filter(), filter);
    w.set_query(query);
    w.invoke_search();
}

async fn click(w: &Orchard, label: &str) {
    let state = (w.get_dialog(), w.get_tasks());
    press(w, label).await;
    ready(w).await;
    if state != (w.get_dialog(), w.get_tasks()) {
        delay(245).await;
    }
}

async fn enter(w: &Orchard, label: &str, text: &str) {
    click(w, label).await;
    for ch in text.chars() {
        let text = slint::SharedString::from(ch.to_string());
        w.window()
            .dispatch_event(WindowEvent::KeyPressed { text: text.clone() });
        w.window().dispatch_event(WindowEvent::KeyReleased { text });
    }
}

fn pass(test: &str) {
    println!("QA PASS {test}");
}

fn requests(dir: &std::path::Path) -> [u64; 2] {
    ["calendar", "reminder"].map(|kind| {
        fs::metadata(dir.join(format!("{kind}.requests")))
            .unwrap()
            .len()
    })
}

async fn scroll_calendar(w: &Orchard, app: &Rc<Controller>) {
    let initial = w.get_month();
    let wheel = |delta_y| {
        w.window().dispatch_event(WindowEvent::PointerScrolled {
            position: slint::LogicalPosition::new(570., 400.),
            delta_x: 0.,
            delta_y,
        })
    };
    let top = || app.calendar.borrow().visible().first;
    let first = top();
    assert_eq!(first, calendar::Calendar::new().visible().first);
    wheel(-12.);
    delay(300).await;
    let small = w.get_week_fraction();
    assert!((0.01..0.4).contains(&small), "fine wheel offset: {small}");
    assert_eq!(w.get_month(), initial);
    assert_eq!(top(), first);
    wheel(-22.);
    delay(300).await;
    let partial = w.get_week_fraction();
    assert!(partial > small && partial < 0.8);
    capture(w, "calendar_motion");
    w.window().set_size(slint::LogicalSize::new(1120., 700.));
    tick().await;
    assert_eq!(top(), first);
    assert!((w.get_week_fraction() - partial).abs() < 0.01);
    w.window().set_size(slint::LogicalSize::new(1256., 780.));
    tick().await;
    pass("pixel_scroll_and_resize");
    click(w, "打开提醒事项").await;
    click(w, "月历").await;
    assert_eq!(top(), first);
    assert!((w.get_week_fraction() - partial).abs() < 0.01);
    pass("keep_partial_week_when_switching_views");
    wheel(-120.);
    delay(300).await;
    assert_eq!((top() - first).num_days(), 7);
    let one_week = w.get_week_fraction();
    assert!(one_week > 0. && one_week < 1.);
    wheel(-325.);
    delay(300).await;
    assert_ne!(w.get_month(), initial);
    assert!((28..=35).contains(&(top() - first).num_days()));
    capture(w, "calendar_cross_month");
    wheel(325.);
    delay(320).await;
    assert_eq!((top() - first).num_days(), 7);
    assert!((w.get_week_fraction() - one_week).abs() < 0.01);
    click(w, "今天").await;
    assert_eq!(top(), first);
    assert!(w.get_week_fraction().abs() < 0.01);
    pass("continuous_weeks_across_month_and_reverse");

    let at = |y| slint::LogicalPosition::new(570., y);
    let left = PointerEventButton::Left;
    w.window().dispatch_event(WindowEvent::PointerPressed {
        position: at(510.),
        button: left,
    });
    for y in [485., 435., 385., 320.] {
        w.window()
            .dispatch_event(WindowEvent::PointerMoved { position: at(y) });
        tick().await;
    }
    capture(w, "calendar_swipe");
    w.window().dispatch_event(WindowEvent::PointerReleased {
        position: at(320.),
        button: left,
    });
    delay(800).await;
    assert!(top() > first, "drag up must advance the weeks");
    assert_eq!(w.get_dialog(), 0);
    let previous = w.get_day();
    for y in [210., 360.] {
        w.window().dispatch_event(WindowEvent::PointerPressed {
            position: at(y),
            button: left,
        });
        w.window().dispatch_event(WindowEvent::PointerReleased {
            position: at(y),
            button: left,
        });
        tick().await;
        if w.get_day() != previous {
            break;
        }
    }
    assert_ne!(w.get_day(), previous, "date cells must remain clickable");
    click(w, "今天").await;
    assert_eq!(w.get_month(), initial);
    assert_eq!(top(), first);
    pass("swipe_and_select_date");
}

async fn phone_update(w: &Orchard, app: &Rc<Controller>, dir: &std::path::Path) {
    let path = dir.join("calendar.json");
    let mut records: Vec<serde_json::Value> =
        serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    let phone = records.iter_mut().find(|r| r["ref"]["id"] == "a").unwrap();
    assert_eq!(phone["ref"]["version"], "2");
    phone["ref"]["version"] = "3".into();
    phone["title"] = "手机端改名".into();
    phone["notes"] = "来自手机".into();
    fs::write(path, serde_json::to_vec(&records).unwrap()).unwrap();

    // Keep the mock response pending until a real Slint click has switched pages.
    fs::write(dir.join("hold"), b"").unwrap();
    let started = Instant::now();
    app.background.expire_interval();
    while !dir.join("calendar.inflight").exists() || !dir.join("reminder.inflight").exists() {
        assert!(
            started.elapsed() < Duration::from_secs(5),
            "auto refresh did not start"
        );
        tick().await;
    }
    assert!(w.get_syncing() && !w.get_busy() && w.get_tasks());
    press(w, "月历").await;
    assert!(!w.get_tasks() && w.get_syncing());
    let items = || app.calendar.borrow().items.clone();
    assert!(items().iter().any(|i| i.title == "手机日程"));
    fs::remove_file(dir.join("hold")).unwrap();
    ready(w).await;
    assert!(w.get_error().is_empty(), "{}", w.get_error());
    assert!(
        items()
            .iter()
            .any(|i| i.title == "手机端改名" && i.notes == "来自手机")
    );
    assert!(!items().iter().any(|i| i.title == "手机日程"));
    pass("nonblocking_auto_refresh_phone_update");
}

// Simulate the same process-wide scheme update that the native winit
// backend sends for ThemeChanged. Never modify Windows personalization.
async fn system_theme(dark: bool) {
    use slint::private_unstable_api::{ensure_context, re_exports::ColorScheme};
    ensure_context().unwrap().set_color_scheme(if dark {
        ColorScheme::Dark
    } else {
        ColorScheme::Light
    });
    tick().await;
}

async fn appearance(w: &Orchard, mode: i32) {
    use slint::platform::Key;
    let delta = mode - w.get_theme_mode();
    click(w, "外观模式").await;
    for key in std::iter::repeat_n(
        if delta > 0 {
            Key::DownArrow
        } else {
            Key::UpArrow
        },
        delta.unsigned_abs() as usize,
    )
    .chain([Key::Return])
    {
        w.window()
            .dispatch_event(WindowEvent::KeyPressed { text: key.into() });
        w.window()
            .dispatch_event(WindowEvent::KeyReleased { text: key.into() });
        tick().await;
    }
    assert_eq!(w.get_theme_mode(), mode);
}

async fn theme_flow(w: &Orchard) {
    assert_eq!(w.get_theme_mode(), 0);
    system_theme(true).await;
    assert!(w.get_dark());
    click(w, "关于 Orchard").await;
    settle_glass(w).await;
    capture(w, "dark_about");
    w.window().set_size(slint::LogicalSize::new(1010., 656.));
    tick().await;
    capture(w, "dark_about_compact");
    w.window().set_size(slint::LogicalSize::new(1256., 780.));
    tick().await;
    appearance(w, 1).await;
    assert!(!w.get_dark());
    system_theme(false).await;
    system_theme(true).await;
    assert!(!w.get_dark());
    appearance(w, 2).await;
    system_theme(false).await;
    assert!(w.get_dark());
    appearance(w, 0).await;
    assert!(!w.get_dark());
    system_theme(true).await;
    assert!(w.get_dark());
    click(w, "关闭").await;
    assert!(w.get_dark() && w.get_theme_mode() == 0);
    capture(w, "dark_month");
    click(w, "＋  新建").await;
    settle_glass(w).await;
    capture(w, "dark_editor");
    click(w, "取消").await;
    system_theme(false).await;
    assert!(!w.get_dark());
    pass("theme_system_live_manual_priority_follow_again");
}

async fn planner_flow(w: &Orchard, app: &Rc<Controller>, dir: &std::path::Path) {
    let items = || app.calendar.borrow().items.clone();
    click(w, "AI 规划").await;
    assert!(!w.get_ai_configured());
    assert!(
        w.get_ai_service().contains("未配置"),
        "{}",
        w.get_ai_message()
    );
    click(w, "关闭").await;
    click(w, "关于 Orchard").await;
    capture(w, "ai_about");
    click(w, "AI API 设置").await;
    w.set_ai_endpoint("https://offline.invalid/v1".into());
    enter(w, "服务商提供的模型 ID", "timeout").await;
    enter(w, "输入 API Key", "test-credential-123").await;
    click(w, "连接测试").await;
    assert!(
        w.get_ai_message().contains("连接超时"),
        "{}",
        w.get_ai_message()
    );
    w.set_ai_model("fixture-model".into());
    click(w, "连接测试").await;
    assert!(
        w.get_ai_message().contains("连接成功"),
        "{}",
        w.get_ai_message()
    );
    assert!(!w.get_ai_configured());
    capture(w, "ai_settings");
    click(w, "保存配置").await;
    assert!(w.get_ai_configured() && w.get_ai_key().is_empty());
    w.set_ai_endpoint("https://another.invalid/v1".into());
    click(w, "连接测试").await;
    assert!(w.get_ai_failed() && w.get_ai_message().contains("连接失败"));
    click(w, "返回").await;
    assert_eq!(w.get_dialog(), 5);
    click(w, "关闭").await;
    pass("ai_unconfigured_test_timeout_save_endpoint_isolation");

    click(w, "登录 iCloud").await;
    fs::write(dir.join("hold"), []).unwrap();
    w.invoke_connect(
        "demo@example.invalid".into(),
        true,
        "".into(),
        "mock-secret".into(),
    );
    delay(260).await;
    press(w, "＋  新建").await;
    delay(260).await;
    assert!(w.get_dialog() == 1 && !w.get_challenge_ready());
    fs::remove_file(dir.join("hold")).unwrap();
    ready(w).await;
    assert!(w.get_challenge_ready() && w.get_dialog() == 1);
    click(w, "取消").await;
    assert!(w.get_challenge_ready() && !w.get_busy() && w.get_dialog() == 0);
    click(w, "输入验证码").await;
    click(w, "取消").await;
    assert!(!w.get_signing_in() && !w.get_syncing() && !w.get_bound());
    assert!(!dir.join("Orchard/icloud.dpapi").exists());
    pass("cancel_2fa_without_persisting_or_late_sign_in");
    click(w, "登录 iCloud").await;
    w.invoke_connect(
        "demo@example.invalid".into(),
        true,
        "mock-only-test-code".into(),
        "mock-secret".into(),
    );
    ready(w).await;
    assert_eq!(w.get_dialog(), 0);
    click(w, "输入验证码").await;
    assert_eq!(w.get_dialog(), 4, "{}", w.get_error());
    w.invoke_verify("123456".into());
    ready(w).await;
    assert!(w.get_bound(), "{}", w.get_error());
    if w.get_dialog() == 3 {
        click(w, "完成").await;
    }
    let initial = items().len();
    assert_eq!(initial, 2);
    assert!(w.get_calendars().row_count() > 100 && w.get_reminder_lists().row_count() > 100);
    assert!(items().iter().all(|item| item.source_index > 100));
    pass("ai_catalog_over_100_stable_destinations");
    // The target is beyond 100 offscreen rows. Use the same callback as the checkbox.
    w.invoke_visibility(0, "calendar-stable".into(), true);
    ready(w).await;
    assert!(
        w.get_calendars()
            .iter()
            .any(|s| s.id == "calendar-stable" && s.hidden)
    );
    system_theme(true).await;
    assert!(w.get_dark());
    click(w, "AI 规划").await;
    assert!(w.get_ai_configured() && w.get_ai_key().is_empty());
    enter(w, "规划需求", "invalid").await;
    click(w, "生成建议").await;
    assert!(w.get_ai_failed() && w.get_suggestions().row_count() == 0);
    w.set_ai_prompt("ask".into());
    click(w, "生成建议").await;
    assert!(
        w.get_ai_message().contains("希望安排在哪一天") && w.get_suggestions().row_count() == 0
    );
    assert_eq!(items().len(), initial);
    pass("ai_clarification_without_write");
    w.set_ai_prompt("wait".into());
    press(w, "生成建议").await;
    tick().await;
    assert!(w.get_ai_waiting());
    click(w, "停止").await;
    assert!(!w.get_ai_waiting() && w.get_ai_message().contains("已停止"));
    pass("ai_cancel_pending_request");
    w.set_ai_prompt("schedule".into());
    click(w, "生成建议").await;
    assert_eq!(w.get_suggestions().row_count(), 4, "{}", w.get_ai_message());
    let rows = w.get_suggestions();
    assert!(rows.row_data(0).unwrap().review.contains("冲突"));
    assert!(rows.row_data(3).unwrap().detail.contains("默认本机"));
    capture(w, "ai_planner");
    w.window().set_size(slint::LogicalSize::new(1010., 656.));
    tick().await;
    capture(w, "ai_compact");
    w.window().set_size(slint::LogicalSize::new(1256., 780.));
    tick().await;
    pass("ai_invalid_response_conflict_and_readonly");
    click(w, "查看建议 · 工作评审").await;
    assert_eq!(w.get_dialog(), 1);
    assert!(!w.get_cloud_form() && w.get_draft().list == 1);
    click(w, "预览建议").await;
    assert_eq!(w.get_dialog(), 14, "{}", w.get_error());
    assert!(w.get_ai_review().contains("冲突"));
    click(w, "返回修改").await;
    click(w, "返回建议").await;
    assert_eq!(items().len(), initial);
    click(w, "查看建议 · 工作评审").await;
    let mut draft = w.get_draft();
    draft.start = "10:00".into();
    draft.finish = "11:00".into();
    draft.title = "评审改期".into();
    w.set_draft(draft);
    click(w, "预览建议").await;
    assert!(w.get_ai_review().contains("未发现冲突") && w.get_preview_text().contains("评审改期"));
    capture(w, "ai_confirmation");
    assert_eq!(items().len(), initial);
    click(w, "确认保存到本机").await;
    assert_eq!(w.get_dialog(), 13, "{}", w.get_error());
    assert!(
        items()
            .iter()
            .any(|i| i.title == "评审改期" && i.list == "工作" && i.time == "10:00")
    );
    assert_eq!(w.get_suggestions().row_count(), 3);
    pass("ai_cancel_edit_recheck_confirm_local_only");
    for (i, title, target) in [(0, "家庭会议", "家庭日历"), (1, "整理记录", "云端清单")]
    {
        click(w, &format!("查看建议 · {title}")).await;
        assert!(w.get_cloud_form());
        click(w, "预览建议").await;
        assert_eq!(w.get_dialog(), 8, "{}", w.get_error());
        assert!(w.get_preview_text().contains(target));
        click(w, "返回修改").await;
        assert!(app.plan.borrow().is_none());
        click(w, "预览建议").await;
        assert_eq!(items().len(), initial + 1 + i);
        click(w, "确认写入 iCloud").await;
        assert!(w.get_dialog() == 0 && w.get_cloud_note().contains("已回读核验"));
        click(w, "规划结果").await;
        assert_eq!(w.get_dialog(), 13, "{}", w.get_error());
        assert!(items().iter().any(|r| r.title == title && r.list == target));
    }
    assert_eq!(items().len(), initial + 3);
    pass("ai_confirm_cloud_calendar_reminder_by_source");
    assert!(
        w.get_calendars()
            .iter()
            .any(|s| s.id == "calendar-stable" && s.hidden)
    );
    assert!(w.get_rows().iter().all(|r| r.reminder || !r.cloud));
    pass("ai_hidden_target_still_available_and_verified");
    w.set_ai_prompt("batch".into());
    click(w, "重新生成").await;
    assert_eq!(w.get_ai_count(), 4, "{}", w.get_ai_message());
    click(w, "查看建议 · 本机复盘").await;
    let mut draft = w.get_draft();
    draft.title = "修改后的复盘".into();
    draft.notes = "保留备注".into();
    w.set_draft(draft);
    click(w, "应用修改").await;
    assert_eq!(w.get_dialog(), 13, "{}", w.get_error());
    // Deselect the offscreen fourth row via the same callback as its checkbox.
    w.invoke_ai_toggle(3);
    click(w, "勾选建议 · 修改后的复盘").await;
    assert_eq!(w.get_ai_count(), 2);
    click(w, "勾选建议 · 修改后的复盘").await;
    assert_eq!(w.get_ai_count(), 3);
    capture(w, "ai_selection");
    click(w, "预览所选 · 3").await;
    assert_eq!(w.get_dialog(), 15, "{}", w.get_ai_message());
    let preview = w.get_preview_text();
    assert!(
        preview.contains("时间重叠")
            && preview.contains("保留备注")
            && !preview.contains("跳过安排")
    );
    click(w, "返回建议").await;
    assert_eq!(items().len(), initial + 3);
    click(w, "预览所选 · 3").await;
    capture(w, "ai_batch_preview");
    fs::write(dir.join("hold"), []).unwrap();
    press(w, "确认写入 3 条").await;
    delay(400).await;
    assert!(w.get_writing() && !w.get_busy() && w.get_dialog() == 0);
    assert!(!w.get_cloud_note().contains("已回读核验"));
    press(w, "＋  新建").await;
    delay(260).await;
    assert_eq!(w.get_dialog(), 1);
    fs::remove_file(dir.join("hold")).unwrap();
    let started = Instant::now();
    while app.process.borrow().is_some() {
        assert!(started.elapsed() < Duration::from_secs(10));
        tick().await;
    }
    assert!(w.get_writing() && w.get_dialog() == 1);
    assert!(!w.get_cloud_note().contains("已回读核验"));
    click(w, "取消").await;
    assert_eq!(w.get_dialog(), 0);
    assert!(w.get_cloud_note().contains("部分失败") && w.get_batch_notice().contains("成功 2 条"));
    capture(w, "batch_background");
    click(w, "规划结果").await;
    assert_eq!(w.get_dialog(), 16, "{}", w.get_error());
    assert!(
        w.get_preview_text().contains("成功 2 条") && w.get_preview_text().contains("未写入"),
        "{}",
        w.get_preview_text()
    );
    capture(w, "ai_partial");
    assert_eq!(items().len(), initial + 5);
    pass("ai_batch_edit_select_cancel_confirm_partial");
    click(w, "返回建议").await;
    assert_eq!(w.get_ai_count(), 1);
    click(w, "刷新来源").await;
    click(w, "预览所选 · 1").await;
    assert_eq!(w.get_dialog(), 15, "{}", w.get_ai_message());
    click(w, "确认写入 1 条").await;
    assert_eq!(w.get_dialog(), 0);
    click(w, "规划结果").await;
    assert!(
        w.get_preview_text().contains("成功 1 条"),
        "{}",
        w.get_preview_text()
    );
    for title in ["修改后的复盘", "云端回访", "批量提醒"] {
        assert_eq!(items().iter().filter(|i| i.title == title).count(), 1);
    }
    assert!(!items().iter().any(|i| i.title == "跳过安排"));
    click(w, "返回建议").await;
    assert_eq!(w.get_ai_count(), 0);
    pass("ai_batch_retry_only_failed");
    w.set_ai_prompt("unknown".into());
    click(w, "重新生成").await;
    click(w, "预览所选 · 1").await;
    click(w, "确认写入 1 条").await;
    assert_eq!(w.get_dialog(), 0);
    assert!(w.get_batch_notice().contains("结果未知") && w.get_cloud_note().contains("结果未知"));
    click(w, "规划结果").await;
    assert!(w.get_preview_text().contains("结果未知"));
    click(w, "返回建议").await;
    w.invoke_ai_toggle(0);
    assert_eq!(w.get_ai_count(), 0);
    assert!(w.get_suggestions().row_data(0).unwrap().blocked);
    pass("ai_unknown_no_replay");
    click(w, "AI API 设置").await;
    click(w, "清除配置").await;
    assert!(w.get_ai_configured());
    click(w, "清除配置").await;
    assert!(!w.get_ai_configured());
    click(w, "返回").await;
    click(w, "关闭").await;
    assert!(w.get_ai_prompt().is_empty() && w.get_suggestions().row_count() == 0);
    assert!(w.get_bound());
    pass("ai_clear_independent_of_icloud");
}

async fn scenario(w: &Orchard, app: &Rc<Controller>, dir: &std::path::Path, phase: &str) {
    if phase == "restore" {
        let started = Instant::now();
        while !dir.join("reminder.inflight").exists() || !dir.join("calendar.inflight").exists() {
            assert!(started.elapsed() < Duration::from_secs(7));
            tick().await;
        }
        assert!(w.get_syncing() && !w.get_busy() && !w.get_challenge_ready());
        press(w, "打开提醒事项").await;
        assert!(w.get_tasks() && w.get_dialog() == 0);
        fs::remove_file(dir.join("hold")).unwrap();
        ready(w).await;
        assert!(w.get_tasks() && !w.get_cloud_note().contains("已同步"));
        click(w, "月历").await;
        pass("nonblocking_restore_keeps_view_and_no_false_success");
    }
    ready(w).await;
    let items = || app.calendar.borrow().items.clone();
    if phase == "ai" {
        planner_flow(w, app, dir).await;
        return;
    }
    if phase == "restore" {
        assert!(w.get_bound() && dir.join("offline_attempt").exists());
        assert!(
            !dir.join("cache_hit").exists(),
            "cache should be loaded by Rust"
        );
        assert!(app.session.borrow().native_cache_hit());
        assert!(w.get_dark() && w.get_theme_mode() == 2);
        system_theme(false).await;
        assert!(w.get_dark());
        assert!(w.get_calendar_folded() && w.get_calendars().row_data(0).unwrap().hidden);
        pass("restart_dark_and_hidden_group_with_encrypted_cache");
        let visible = app.calendar.borrow().visible();
        let profile = app.session.borrow().profile.clone();
        let samples = app
            .runtime
            .spawn(async move {
                let mut wrong = profile.clone();
                wrong.china = !profile.china;
                let region = cloud::cached(&wrong, visible).await;
                wrong = profile.clone();
                wrong.account = "different@example.invalid".into();
                let identity = cloud::cached(&wrong, visible).await;
                let mut later = visible;
                later.first += chrono::TimeDelta::days(400);
                later.end += chrono::TimeDelta::days(400);
                let range = cloud::cached(&profile, later).await;
                [identity, region, range]
                    .into_iter()
                    .flatten()
                    .all(|s| s.is_none())
            })
            .await
            .unwrap();
        assert!(samples);
        assert!(w.get_sync_report().contains("未成功"));
        pass("native_cache_account_region_and_range_isolation");
        assert!(
            w.get_cloud_note().contains("缓存"),
            "{}",
            w.get_cloud_note()
        );
        assert!(items().iter().any(|i| i.title == "本机日程" && i.id > 0));
        assert!(
            items()
                .iter()
                .any(|i| i.title == "手机端改名" && i.notes == "来自手机")
        );
        assert!(items().iter().any(|i| i.title == "手机提醒" && i.done));
        assert!(!items().iter().any(|i| i.title == "云端备忘"));
        click(w, "手机提醒").await;
        assert!(!w.get_mutable_entry());
        assert!(w.get_entry_note().contains("本地缓存"));
        click(w, "关闭").await;
        assert_eq!(w.get_calendars().row_count(), 3);
        assert_eq!(w.get_reminder_lists().row_count(), 1);
        assert!(!w.get_reminder_state().auth && !w.get_cloud_problem().is_empty());
        pass("offline_restart_encrypted_cache");
        assert!(w.get_reduce_motion() && w.get_interval() == 2);
        pass("persistent_sync_interval_and_reduced_motion");
        fs::remove_file(dir.join("offline")).unwrap();
        click(w, "重试同步").await;
        assert!(w.get_cloud_problem().is_empty() && w.get_cloud_note().contains("已同步"));
        assert!(w.get_error().is_empty(), "{}", w.get_error());
        assert!(w.get_bound() && dir.join("resumed").exists());
        assert!(items().iter().any(|i| i.title == "手机提醒" && i.done));
        pass("restart_and_resume_without_password");
        let report = w.get_sync_report();
        assert!(report.contains("网页未确认受信任设备 · 尝试换票"));
        assert!(report.contains("已换票 · 已更新"));
        assert!(w.get_reminder_state().ok && !w.get_reminder_state().auth);
        pass("renewed_session_diagnostics_and_status");
        click(w, "展开日历").await;
        assert!(w.get_calendars().row_data(0).unwrap().hidden);
        assert!(items().iter().any(|r| r.title == "手机端改名"));
        assert!(w.get_rows().iter().all(|r| r.reminder || !r.cloud));
        click(w, "显示日历 · 家庭日历").await;
        capture(w, "dark_combined");
        click(w, "日历 · 节假日").await;
        assert_eq!(w.get_rows().row_count(), 0);
        click(w, "＋  新建").await;
        assert_eq!(w.get_dialog(), 0);
        assert!(w.get_error().contains("只读"));
        click(w, "日历 · 项目").await;
        click(w, "＋  新建").await;
        assert_eq!(w.get_dialog(), 1);
        assert!(w.get_cloud_form() && w.get_draft().list == 1);
        click(w, "取消").await;
        pass("readonly_and_empty_calendar_destinations");
        click(w, "日历 · 家庭日历").await;
        assert_eq!(w.get_source_id(), "calendar-stable");
        assert!(w.get_rows().row_count() > 0);
        assert_eq!(
            w.get_rows().row_data(0).unwrap().tint,
            slint::Color::from_rgb_u8(84, 113, 194)
        );
        click(w, "隐藏日历 · 节假日").await;
        fs::write(dir.join("renamed"), []).unwrap();
        click(w, "刷新全部").await;
        assert_eq!(w.get_source_id(), "calendar-stable");
        assert_eq!(w.get_rows().row_data(0).unwrap().source, "家庭安排");
        assert!(
            w.get_calendars()
                .iter()
                .any(|s| s.id == "shared" && s.hidden)
        );
        click(w, "隐藏日历 · 家庭安排").await;
        fs::remove_file(dir.join("renamed")).unwrap();
        click(w, "刷新全部").await;
        assert!(w.get_calendars().row_data(0).unwrap().hidden);
        assert!(w.get_rows().iter().all(|r| r.reminder || !r.cloud));
        assert!(items().iter().any(|r| r.list == "家庭日历"));
        fs::write(dir.join("renamed"), []).unwrap();
        click(w, "刷新全部").await;
        assert!(
            w.get_calendars()
                .iter()
                .any(|s| s.name == "家庭安排" && s.hidden)
        );
        capture(w, "dark_hidden");
        click(w, "显示日历 · 家庭安排").await;
        click(w, "日历 · 家庭安排").await;
        assert!(w.get_rows().row_count() > 0);
        pass("hidden_stable_id_reorder_rename_refresh_and_restore");
        capture(w, "catalog");
        click(w, "只看 iCloud 日历").await;
        click(w, "＋  新建").await;
        assert_eq!(w.get_draft().list, 1);
        click(w, "取消").await;
        click(w, "清单 · 云端清单").await;
        assert_eq!(w.get_source_id(), "reminder-stable");
        assert!(w.get_tasks());
        assert_eq!(w.get_rows().row_count(), 1);
        click(w, "全部来源").await;
        pass("stable_filter_color_rename_default_and_list");
        capture(w, "dark_tasks");
        click(w, "iCloud 账户").await;
        settle_glass(w).await;
        capture(w, "account");
        assert!(w.get_calendar_state().ok && w.get_reminder_state().ok);
        assert!(!w.get_calendar_state().stamp.is_empty());
        click(w, "更新登录凭据").await;
        capture(w, "credentials");
        click(w, "返回同步状态").await;
        let before = requests(dir);
        click(w, "立即同步").await;
        assert_eq!(w.get_dialog(), 3);
        assert!(requests(dir).iter().zip(before).all(|(n, b)| *n > b));
        pass("account_credentials_and_refresh");
        click(w, "同步耗时").await;
        assert_eq!(w.get_dialog(), 10);
        let report = w.get_sync_report();
        for part in [
            "iCloud 日历",
            "iCloud 提醒事项",
            "启动凭据读取",
            "最近本地快照",
            "增量检查 6",
            "HTTP 调用 3 次",
            "手动",
        ] {
            assert!(report.contains(part), "missing timing section {part}");
        }
        for private in [
            "fixture-private-value",
            "example.invalid",
            "手机提醒",
            "手机端改名",
            "mock-only",
        ] {
            assert!(!report.contains(private));
        }
        for part in [
            "icloud.com.cn 3 次",
            "批量 2 个",
            "私有清单发现",
            "新增或未知记录",
        ] {
            assert!(report.contains(part), "missing diagnostics {part}");
        }
        pass("batch_delta_and_domain_diagnostics");
        capture(w, "timings");
        click(w, "复制统计").await;
        click(w, "返回账户").await;
        assert_eq!(w.get_dialog(), 3);
        pass("copy_private_sync_timings");
        fs::write(dir.join("denied"), []).unwrap();
        click(w, "立即同步").await;
        assert!(w.get_calendar_state().ok && !w.get_reminder_state().auth);
        assert!(w.get_reminder_state().failed && w.get_cloud_problem().contains("访问被拒"));
        assert!(w.get_sync_report().contains("验证返回 403"));
        assert!(items().iter().any(|i| i.title == "手机提醒"));
        fs::remove_file(dir.join("denied")).unwrap();
        click(w, "立即同步").await;
        assert!(w.get_reminder_state().ok);
        pass("access_denied_keeps_session_and_allows_manual_restore");
        fs::write(dir.join("expired"), []).unwrap();
        click(w, "立即同步").await;
        assert!(
            w.get_reminder_state().auth
                && w.get_calendar_state().ok
                && !w.get_cloud_problem().is_empty()
                && !w.get_cloud_note().contains("已同步")
        );
        assert!(items().iter().any(|i| i.title == "手机提醒"));
        assert_eq!(w.get_reminder_lists().row_count(), 1);
        fs::remove_file(dir.join("expired")).unwrap();
        click(w, "完成").await;
        click(w, "iCloud 账户").await;
        click(w, "立即同步").await;
        assert!(w.get_reminder_state().ok && !w.get_reminder_state().auth);
        assert_eq!(w.get_dialog(), 3);
        pass("expired_service_retains_data_and_recovers_independently");
        fs::write(dir.join("ordered"), []).unwrap();
        let file = dir.join("reminder.json");
        let mut rows: serde_json::Value =
            serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
        rows[0]["date"] = "".into();
        rows[0]["notes"] = "".into();
        rows[0]["done"] = false.into();
        rows[0]["urgent"] = 2.into();
        fs::write(&file, serde_json::to_vec(&rows).unwrap()).unwrap();
        click(w, "立即同步").await;
        click(w, "完成").await;
        click(w, "清单 · 云端清单").await;
        assert_eq!(w.get_task_lists().row_count(), 0);
        click(w, "＋  新建").await;
        assert!(w.get_error().contains("手动排序"));
        click(w, "手机提醒").await;
        assert!(w.get_existing_only() && w.get_mutable_entry());
        assert!(w.get_entry_note().contains("仅可修改"));
        assert!(
            ElementHandle::find_by_accessible_label(w, "删除…")
                .next()
                .is_none()
        );
        capture(w, "manual_order_detail");
        assert_eq!(w.get_urgent_state(), 2);
        click(w, "开启紧急").await;
        assert!(w.get_error().contains("日期和时间") && w.get_dialog() == 11);
        let mut d = w.get_draft();
        assert!(d.date.is_empty() && d.notes.is_empty() && d.start.is_empty() && d.priority == 0);
        d.title = "已修改提醒".into();
        d.date = chrono::Local::now().date_naive().to_string().into();
        d.start = "12:30".into();
        w.set_draft(d);
        enter(w, "提醒备注", "保留排序").await;
        click(w, "高").await;
        let draft = w.get_draft();
        let before = requests(dir);
        click(w, "关闭紧急").await;
        assert_eq!(w.get_draft(), draft);
        assert!(w.get_error().contains("保存更改"));
        click(w, "月历").await;
        assert_eq!(w.get_dialog(), 18);
        capture(w, "leave_detail");
        click(w, "预览写入").await;
        assert_eq!(w.get_dialog(), 8);
        click(w, "取消").await;
        assert_eq!(w.get_dialog(), 11);
        assert_eq!(w.get_draft(), draft);
        assert_eq!(requests(dir), before);
        click(w, "全部来源").await;
        click(w, "预览写入").await;
        assert_eq!(w.get_dialog(), 8, "{}", w.get_error());
        assert!(w.get_preview_text().contains("保留排序"));
        assert!(items().iter().any(|i| i.title == "手机提醒"));
        click(w, "确认写入 iCloud").await;
        assert_eq!(w.get_filter(), 0);
        assert_eq!(requests(dir), [before[0], before[1] + 1]);
        pass("sidebar_cloud_preview_cancel_confirm_once");
        assert!(items().iter().any(|i| i.title == "已修改提醒"
            && i.notes == "保留排序"
            && i.time == "12:30"
            && i.urgent == 2
            && i.priority == 1));
        let sent = requests(dir);
        click(w, "已修改提醒").await;
        click(w, "开启紧急").await;
        assert_eq!(w.get_dialog(), 8);
        assert!(w.get_preview_text().contains("开启紧急提醒"));
        click(w, "取消").await;
        assert_eq!(requests(dir), sent);
        click(w, "已修改提醒").await;
        click(w, "开启紧急").await;
        click(w, "确认写入 iCloud").await;
        assert_eq!(requests(dir), [sent[0], sent[1] + 1]);
        assert!(
            items()
                .iter()
                .any(|i| i.title == "已修改提醒" && i.urgent == 1)
        );
        pass("urgent_unknown_edit_and_explicit_enable_preview_cancel");
        for (label, done) in [("标为完成", true), ("恢复未完成", false)] {
            click(w, "已修改提醒").await;
            assert!(w.get_mutable_entry() && w.get_urgent_state() == 1);
            if done {
                capture(w, "urgent_enabled");
            }
            click(w, label).await;
            assert_eq!(w.get_dialog(), 8);
            click(w, "确认写入 iCloud").await;
            assert!(
                items()
                    .iter()
                    .any(|i| i.title == "已修改提醒" && i.done == done)
            );
        }
        pass("ordered_existing_only_edit_complete_reopen");
        click(w, "已修改提醒").await;
        click(w, "关闭紧急").await;
        assert!(w.get_preview_text().contains("关闭紧急提醒"));
        click(w, "确认写入 iCloud").await;
        assert!(
            items()
                .iter()
                .any(|i| i.title == "已修改提醒" && i.urgent == 0 && i.notes == "保留排序")
        );
        pass("urgent_complete_reopen_then_disable_verified");
        fs::write(dir.join("no_person"), []).unwrap();
        click(w, "已修改提醒").await;
        click(w, "开启紧急").await;
        click(w, "确认写入 iCloud").await;
        assert!(w.get_write_notice().contains("紧急提醒标识"));
        assert!(!w.get_cloud_note().contains("已回读"));
        click(w, "已修改提醒").await;
        assert!(w.get_mutable_entry() && w.get_urgent_state() == 0);
        click(w, "关闭").await;
        fs::remove_file(dir.join("no_person")).unwrap();
        pass("urgent_no_identity_does_not_lock_reminders");
        for (flag, reason) in [("linked", "子任务"), ("mismatched", "对应关系")] {
            fs::write(dir.join(flag), []).unwrap();
            click(w, "刷新全部").await;
            click(w, "已修改提醒").await;
            assert!(!w.get_mutable_entry() && w.get_entry_note().contains(reason));
            click(w, "月历").await;
            assert!(!w.get_tasks() && w.get_dialog() == 0);
            click(w, "打开提醒事项").await;
            fs::remove_file(dir.join(flag)).unwrap();
        }
        pass("linked_and_mismatched_reference_readonly_reasons");
        click(w, "iCloud 账户").await;
        click(w, "退出登录").await;
        assert_eq!(w.get_dialog(), 9);
        click(w, "退出并清除").await;
        assert!(!w.get_bound() && !dir.join("Orchard/icloud.dpapi").exists());
        assert!(!dir.join("Orchard/icloud-cache.sqlite3").exists());
        assert!(w.get_sync_report().is_empty());
        assert_eq!(items().len(), 1);
        pass("logout_keeps_local_data_only");
        return;
    }
    assert!(w.get_error().is_empty(), "startup: {}", w.get_error());
    if phase == "signed_out" {
        assert!(!w.get_bound() && items().len() == 1 && items()[0].id > 0);
        pass("signed_out_after_restart");
        click(w, "最大化").await;
        assert!(w.window().is_maximized());
        click(w, "还原").await;
        assert!(!w.window().is_maximized());
        click(w, "最小化").await;
        assert!(w.window().is_minimized());
        w.window().set_minimized(false);
        click(w, "关闭窗口").await;
        assert!(!w.window().is_visible());
        pass("custom_window_controls");
        return;
    }
    assert!(!w.get_bound() && items().is_empty());
    w.window().set_size(slint::LogicalSize::new(1010., 656.));
    tick().await;
    capture(w, "compact");
    w.window().set_size(slint::LogicalSize::new(1256., 780.));
    tick().await;
    capture(w, "month");
    click(w, "关于 Orchard").await;
    settle_glass(w).await;
    capture(w, "about");
    click(w, "关闭").await;
    assert_eq!(w.get_dialog(), 0);
    assert_eq!(w.get_frosted().size().width, 0);
    pass("workspace_blur_released_on_close");
    pass("settings_panel");
    theme_flow(w).await;
    scroll_calendar(w, app).await;
    click(w, "＋  新建").await;
    assert_eq!(w.get_dialog(), 1);
    click(w, "全天").await;
    assert_eq!(w.get_draft().start, "09:00");
    assert_eq!(w.get_draft().finish, "10:00");
    settle_glass(w).await;
    capture(w, "editor");
    click(w, "全天").await;
    assert!(w.get_draft().start.is_empty() && w.get_draft().finish.is_empty());
    pass("all_day_and_duration");

    click(w, "保存到本机").await;
    assert!(!w.get_error().is_empty() && items().is_empty());
    enter(w, "日程标题", "本机日程").await;
    click(w, "保存到本机").await;
    assert_eq!(items().len(), 1, "{}", w.get_error());
    pass("local_validation_and_create");
    click(w, "打开提醒事项").await;
    click(w, "＋  添加提醒事项").await;
    enter(w, "要提醒你什么？", "草稿测试").await;
    click(w, "保存到本机").await;
    click(w, "草稿测试").await;
    assert_eq!(w.get_dialog(), 11);
    click(w, "月历").await;
    assert_eq!(w.get_dialog(), 0);
    assert!(!w.get_tasks());
    click(w, "打开提醒事项").await;
    click(w, "草稿测试").await;
    click(w, "高").await;
    click(w, "隐藏个人").await;
    assert_eq!(w.get_dialog(), 18);
    click(w, "取消").await;
    assert_eq!(w.get_draft().priority, 1);
    click(w, "个人").await;
    click(w, "放弃更改").await;
    assert_eq!(w.get_filter(), 1);
    click(w, "草稿测试").await;
    assert_eq!(w.get_draft().priority, 0);
    pass("local_sidebar_clean_cancel_discard_no_save");
    click(w, "中").await;
    let mut local = w.get_draft();
    local.notes = "本机备注".into();
    local.start = "19:00".into();
    w.set_draft(local);
    w.window().set_size(slint::LogicalSize::new(1010., 656.));
    tick().await;
    capture(w, "local_task_compact");
    click(w, "全部来源").await;
    click(w, "保存并继续").await;
    assert_eq!(w.get_filter(), 0);
    assert_eq!(w.get_dialog(), 0);
    assert!(items().iter().any(|i| i.title == "草稿测试"
        && i.priority == 5
        && i.time == "19:00"
        && i.notes == "本机备注"));
    click(w, "草稿测试").await;
    click(w, "删除…").await;
    click(w, "取消").await;
    assert_eq!(w.get_dialog(), 11);
    click(w, "删除…").await;
    click(w, "确认删除").await;
    assert_eq!(items().len(), 1);
    click(w, "月历").await;
    w.window().set_size(slint::LogicalSize::new(1256., 780.));
    tick().await;
    pass("inline_local_reminder_and_priority");
    click(w, "登录 iCloud").await;
    capture(w, "login");
    enter(w, "Apple 账户邮箱", "demo@example.invalid").await;
    enter(
        w,
        "App 专用密码    xxxx-xxxx-xxxx-xxxx",
        "mock-only-test-code",
    )
    .await;
    enter(w, "Apple 账户密码", "mock-secret").await;
    click(w, "登录").await;
    assert_eq!(w.get_dialog(), 0);
    assert!(w.get_signing_in() && w.get_challenge_ready());
    click(w, "＋  新建").await;
    click(w, "取消").await;
    assert!(w.get_challenge_ready());
    capture(w, "challenge_ready");
    click(w, "输入验证码").await;
    assert_eq!(w.get_dialog(), 4, "{}", w.get_error());
    click(w, "未收到通知？改用短信").await;
    assert_eq!(w.get_dialog(), 0);
    click(w, "输入验证码").await;
    assert!(w.get_delivery().contains("短信"));
    click(w, "验证").await;
    assert!(!w.get_error().is_empty());
    enter(w, "六位验证码", "123456").await;
    fs::write(dir.join("hold"), []).unwrap();
    press(w, "验证").await;
    delay(260).await;
    assert!(w.get_syncing() && !w.get_busy() && w.get_dialog() == 0 && !w.get_bound());
    press(w, "打开提醒事项").await;
    delay(260).await;
    assert!(w.get_tasks() && w.get_signing_in());
    capture(w, "background_login");
    fs::remove_file(dir.join("hold")).unwrap();
    ready(w).await;
    assert!(w.get_tasks() && w.get_cloud_note().contains("已同步") && w.get_dialog() == 0);
    click(w, "月历").await;
    pass("nonblocking_login_manual_challenge_and_verified_badge");
    assert!(w.get_bound(), "{}", w.get_error());
    assert_eq!(items().len(), 3, "{}", w.get_error());
    assert_eq!(w.get_rows().row_count(), 3);
    capture(w, "combined");
    pass("single_login_sms_and_combined_workspace");
    let before_visibility = requests(dir);
    click(w, "打开提醒事项").await;
    click(w, "手机提醒").await;
    click(w, "折叠日历").await;
    assert!(w.get_calendar_folded() && w.get_dialog() == 0);
    click(w, "展开日历").await;
    click(w, "手机提醒").await;
    click(w, "隐藏清单 · 云端清单").await;
    assert_eq!(w.get_dialog(), 0);
    click(w, "显示清单 · 云端清单").await;
    click(w, "手机提醒").await;
    click(w, "日历 · 家庭日历").await;
    assert!(!w.get_tasks() && w.get_dialog() == 0 && w.get_filter() == 4);
    click(w, "全部来源").await;
    pass("cloud_sidebar_clean_fold_hide_switch_source");
    click(w, "折叠日历").await;
    assert!(w.get_calendar_folded() && w.get_rows().row_count() == 3);
    capture(w, "folded_calendar");
    click(w, "展开日历").await;
    click(w, "日历 · 家庭日历").await;
    assert_eq!(w.get_rows().row_count(), 1);
    click(w, "隐藏日历 · 家庭日历").await;
    assert_eq!(w.get_filter(), 0);
    assert!(w.get_calendars().row_data(0).unwrap().hidden && w.get_rows().row_count() == 2);
    assert_eq!(items().len(), 3);
    click(w, "隐藏清单 · 云端清单").await;
    assert_eq!(w.get_rows().row_count(), 1);
    assert_eq!(w.get_pending(), 0);
    click(w, "隐藏个人").await;
    assert_eq!(w.get_rows().row_count(), 0);
    capture(w, "hidden_groups");
    click(w, "显示个人").await;
    click(w, "显示清单 · 云端清单").await;
    click(w, "显示日历 · 家庭日历").await;
    assert_eq!(w.get_rows().row_count(), 3);
    assert_eq!(requests(dir), before_visibility);
    pass("fold_and_hide_independent_filter_counts_local_and_icloud");
    click(w, "个人").await;
    assert_eq!(w.get_rows().row_count(), 1);
    click(w, "全部来源").await;
    assert_eq!(w.get_rows().row_count(), 3);
    enter(w, "搜索日程与提醒", "手机").await;
    assert_eq!(w.get_rows().row_count(), 2);
    pass("source_filter_and_search");
    let before = requests(dir);
    let month = w.get_month();
    let started = Instant::now();
    click(w, "下个月").await;
    assert_ne!(w.get_month(), month);
    assert!(app.background.navigation_idle());
    click(w, "今天").await;
    click(w, "上个月").await;
    assert_ne!(w.get_month(), month);
    click(w, "今天").await;
    assert_eq!(w.get_month(), month);
    assert_eq!(requests(dir), before);
    println!(
        "PERF adjacent_month_round_trips={:?} requests=0",
        started.elapsed()
    );
    pass("prefetched_adjacent_months");
    fs::write(dir.join("hold"), []).unwrap();
    press(w, "刷新全部").await;
    let started = Instant::now();
    while !dir.join("reminder.inflight").exists() || !dir.join("calendar.inflight").exists() {
        assert!(started.elapsed() < Duration::from_secs(6));
        tick().await;
    }
    sidebar_during_sync(w, false).await;
    pass("detail_sidebar_during_background_refresh");
    press(w, "搜索日程与提醒").await;
    let text: slint::SharedString = "端".into();
    w.window()
        .dispatch_event(WindowEvent::KeyPressed { text: text.clone() });
    w.window().dispatch_event(WindowEvent::KeyReleased { text });
    let query = w.get_query();
    assert!(w.get_syncing() && query.contains("端"));
    fs::remove_file(dir.join("hold")).unwrap();
    ready(w).await;
    assert_eq!(w.get_query(), query);
    w.set_query("手机".into());
    w.invoke_search();
    assert!(w.get_cloud_note().contains("已同步"));
    assert!(w.get_error().is_empty() && items().len() == 3);
    let after = requests(dir);
    assert!(after[0] > before[0] && after[1] > before[1]);
    pass("navigate_and_refresh");
    assert!(w.get_calendar_status().contains("增量") && w.get_reminder_status().contains("增量"));
    for kind in ["calendar", "reminder"] {
        assert_eq!(
            fs::metadata(dir.join(format!("{kind}.starts")))
                .unwrap()
                .len(),
            1,
            "{kind} should reuse its process"
        );
    }
    pass("reuse_both_workers_and_render_sync_modes");

    // Move quickly beyond the prefetched window. Only the final month should
    // cause a single request per service. Then return to today's cached range.
    for _ in 0..4 {
        w.invoke_navigate(1);
    }
    assert_eq!(requests(dir), after);
    let wait_batch = async || {
        let started = Instant::now();
        while !w.get_syncing() {
            assert!(
                started.elapsed() < Duration::from_secs(5),
                "navigation did not schedule a refresh"
            );
            tick().await;
        }
        ready(w).await;
    };
    wait_batch().await;
    assert_eq!(requests(dir), after.map(|n| n + 1));
    assert_eq!(w.get_rows().row_count(), 0);
    w.invoke_navigate(0);
    wait_batch().await;
    assert_eq!(requests(dir), after.map(|n| n + 2));
    assert_eq!(w.get_rows().row_count(), 2);
    pass("rapid_navigation_coalesces_and_restores");
    click(w, "＋  新建").await;
    click(w, "保存到").await;
    use slint::platform::Key;
    for key in [Key::DownArrow, Key::DownArrow, Key::DownArrow, Key::Return] {
        w.window()
            .dispatch_event(WindowEvent::KeyPressed { text: key.into() });
        w.window()
            .dispatch_event(WindowEvent::KeyReleased { text: key.into() });
        tick().await;
    }
    assert!(w.get_cloud_form());
    enter(w, "日程标题", "云端新建").await;
    click(w, "保存到 iCloud").await;
    assert_eq!(w.get_dialog(), 8, "{}", w.get_error());
    assert!(w.get_preview_text().contains("家庭日历"));
    assert_eq!(items().len(), 3);
    assert!(
        w.get_preview_text().contains("云端新建"),
        "fixture preview: {}",
        w.get_preview_text()
    );
    let sent = requests(dir);
    fs::write(dir.join("hold"), []).unwrap();
    press(w, "确认写入 iCloud").await;
    delay(260).await;
    assert!(
        w.get_dialog() == 0
            && w.get_writing()
            && !w.get_busy()
            && w.get_cloud_note().contains("写入核验中")
    );
    press(w, "关闭窗口").await;
    assert!(w.get_close_deferred() && w.get_writing());
    sidebar_during_sync(w, true).await;
    pass("readonly_detail_sidebar_during_background_write");
    w.invoke_submit();
    w.invoke_refresh();
    press(w, "下个月").await;
    delay(280).await;
    let page = w.get_month();
    capture(w, "background_write");
    press(w, "＋  新建").await;
    delay(260).await;
    assert_eq!(w.get_dialog(), 1);
    let mut draft = w.get_draft();
    draft.title = "另一份未保存的本机草稿".into();
    w.set_draft(draft.clone());
    fs::remove_file(dir.join("hold")).unwrap();
    ready(w).await;
    assert_eq!(w.get_dialog(), 1);
    assert_eq!(w.get_draft(), draft);
    assert_eq!(w.get_month(), page);
    assert_eq!(w.get_query(), "手机");
    assert_eq!(requests(dir), [sent[0] + 1, sent[1]]);
    assert!(w.get_cloud_note().contains("已回读核验"));
    click(w, "取消").await;
    click(w, "今天").await;
    pass("background_write_keeps_navigation_draft_and_no_double_submit");
    capture(w, "calendar_write");
    assert_eq!(w.get_dialog(), 0);

    assert!(
        items().iter().any(|i| i.title == "云端新建" && i.id == 0),
        "{}",
        w.get_error()
    );
    pass("create_calendar_with_preview");
    click(w, "手机日程").await;
    click(w, "删除…").await;
    click(w, "取消").await;
    assert!(items().iter().any(|i| i.title == "手机日程"));
    pass("cancel_cloud_delete");
    click(w, "手机日程").await;
    click(w, "编辑").await;
    assert_eq!(w.get_dialog(), 7);
    let mut d = w.get_draft();
    assert_eq!(d.source.as_str(), "家庭日历");
    assert_eq!(d.notes.as_str(), "手机原备注");
    let today = d.date.parse::<chrono::NaiveDate>().unwrap();
    let moved = today
        .with_day(if today.day() == 1 { 2 } else { 1 })
        .unwrap()
        .to_string();
    d.date = moved.as_str().into();
    d.start = "13:20".into();
    d.finish = "14:50".into();
    d.notes = "出发\n取票".into();
    w.set_draft(d);
    tick().await;
    capture(w, "edit_calendar");
    click(w, "预览写入").await;
    assert_eq!(w.get_dialog(), 8, "{}", w.get_error());
    assert!(w.get_preview_text().contains("取票"));
    assert!(
        items()
            .iter()
            .any(|i| i.title == "手机日程" && i.time == "09:00")
    );
    click(w, "确认写入 iCloud").await;
    assert!(items().iter().any(|i| i.title == "手机日程"
        && i.date == moved
        && i.time == "13:20"
        && i.end == "14:50"
        && i.notes == "出发\n取票"));
    pass("edit_phone_calendar_day_time_and_notes");
    click(w, "打开提醒事项").await;
    assert!(w.get_tasks());
    click(w, "筛选已完成").await;
    assert_eq!(w.get_rows().row_count(), 0);
    click(w, "筛选全部").await;
    assert!(w.get_rows().row_data(0).unwrap().group_count > 0);
    capture(w, "grouped");
    pass("reminder_group_tabs");
    click(w, "手机提醒").await;
    assert_eq!(w.get_draft().notes, "手机端备注");
    click(w, "标为完成").await;
    click(w, "确认写入 iCloud").await;
    assert!(items().iter().any(|i| i.title == "手机提醒" && i.done));
    pass("complete_phone_reminder");
    let disk = dir.join("reminder.json");
    let s = fs::read_to_string(&disk).unwrap();
    fs::write(&disk, s.replace("\"version\": \"2\"", "\"version\": \"3\"")).unwrap();
    click(w, "手机提醒").await;
    click(w, "恢复未完成").await;
    click(w, "确认写入 iCloud").await;
    assert!(
        w.get_write_notice().contains("远端已更改"),
        "{}",
        w.get_write_notice()
    );
    assert_eq!(w.get_cloud_note(), "写入失败");
    click(w, "查看原内容").await;
    assert!(w.get_failed_preview().contains("手机提醒"));
    click(w, "返回工作区").await;
    click(w, "知道了").await;
    assert!(w.get_failed_preview().is_empty());
    assert!(items().iter().any(|i| i.title == "手机提醒" && i.done));
    click(w, "刷新全部").await;
    assert!(w.get_error().is_empty());
    pass("conflict_then_refresh");
    click(w, "只看 iCloud 提醒事项").await;
    click(w, "＋  新建").await;
    assert!(w.get_cloud_form() && w.get_draft().reminder);
    enter(w, "要提醒你什么？", "云端备忘").await;
    capture(w, "create_icloud_reminder");
    click(w, "保存到 iCloud").await;
    click(w, "确认写入 iCloud").await;
    assert!(
        items()
            .iter()
            .any(|item| item.title == "云端备忘" && item.reminder)
    );
    click(w, "云端备忘").await;
    assert_eq!(w.get_dialog(), 11);
    let mut d = w.get_draft();
    assert_eq!(d.source.as_str(), "云端清单");
    d.date = today.to_string().into();
    d.start = "17:30".into();
    w.set_draft(d);
    enter(w, "提醒备注", "重复备注").await;
    click(w, "重复频率").await;
    for key in [Key::DownArrow, Key::DownArrow, Key::Return] {
        w.window()
            .dispatch_event(WindowEvent::KeyPressed { text: key.into() });
        w.window()
            .dispatch_event(WindowEvent::KeyReleased { text: key.into() });
        tick().await;
    }
    assert_eq!(w.get_draft().frequency, 2);
    let mut d = w.get_draft();
    d.every = "2".into();
    w.set_draft(d);
    tick().await;
    click(w, "高").await;
    assert_eq!(w.get_draft().priority, 1);
    capture(w, "edit_reminder");
    w.window().set_size(slint::LogicalSize::new(1010., 656.));
    tick().await;
    capture(w, "edit_reminder_compact");
    w.window().set_size(slint::LogicalSize::new(1256., 780.));
    tick().await;
    click(w, "手机提醒").await;
    assert_eq!(w.get_dialog(), 11);
    assert!(w.get_error().contains("保存更改"));
    assert_eq!(w.get_draft().title, "云端备忘");
    pass("protect_unsaved_reminder_changes");
    click(w, "预览写入").await;
    assert_eq!(w.get_dialog(), 8, "{}", w.get_error());
    assert!(w.get_preview_text().contains("17:30"));
    assert!(w.get_preview_text().contains("每 2 周"));
    assert!(w.get_preview_text().contains("重复备注"));
    capture(w, "preview_repeat");
    assert!(
        items()
            .iter()
            .any(|i| i.title == "云端备忘" && i.priority == 0)
    );
    click(w, "确认写入 iCloud").await;
    assert!(items().iter().any(|i| i.title == "云端备忘"
        && i.date == today.to_string()
        && i.time == "17:30"
        && i.priority == 1));
    pass("edit_reminder_due_and_priority");
    click(w, "云端备忘").await;
    assert_eq!(w.get_draft().priority, 1);
    let mut d = w.get_draft();
    assert!(w.get_repeating());
    assert_eq!(d.frequency, 2);
    assert_eq!(d.every, "2");
    assert_eq!(d.notes, "重复备注");
    d.notes = "".into();
    d.frequency = 0;
    w.set_draft(d);
    tick().await;
    click(w, "预览写入").await;
    assert!(w.get_preview_text().contains("不重复"));
    assert!(w.get_preview_text().contains("备注：无"));
    click(w, "确认写入 iCloud").await;
    click(w, "云端备忘").await;
    assert!(w.get_draft().notes.is_empty() && w.get_draft().frequency == 0 && !w.get_repeating());
    pass("reminder_notes_and_recurrence_roundtrip");
    click(w, "删除…").await;
    assert!(w.get_preview_text().contains("删除"));
    click(w, "确认写入 iCloud").await;
    assert!(!items().iter().any(|item| item.title == "云端备忘"));
    pass("reminder_create_and_confirmed_delete");
    phone_update(w, app, dir).await;
    for kind in ["calendar", "reminder"] {
        assert_eq!(
            fs::metadata(dir.join(format!("{kind}.starts")))
                .unwrap()
                .len(),
            1,
            "{kind} must stay connected through writes"
        );
    }
    pass("reuse_after_writes_and_conflict_recovery");
    click(w, "隐藏日历 · 家庭日历").await;
    click(w, "折叠日历").await;
    assert!(w.get_calendar_folded() && w.get_calendars().row_data(0).unwrap().hidden);
    click(w, "关于 Orchard").await;
    appearance(w, 2).await;
    click(w, "减少动态效果").await;
    assert!(w.get_reduce_motion());
    w.set_interval(2);
    click(w, "关闭").await;
    assert!(w.get_reduce_motion() && w.get_interval() == 2);
    assert!(dir.join("Orchard/icloud-cache.sqlite3").is_file());
    for marker in ["resumed", "cache_hit"] {
        let path = dir.join(marker);
        if path.exists() {
            fs::remove_file(path).unwrap();
        }
    }
    fs::write(dir.join("offline"), b"").unwrap();
    fs::write(dir.join("hold"), []).unwrap();
}

#[test]
#[ignore = "Run scripts/ui_regression.py for isolated storage and separate restarts"]
fn desktop_flow() {
    let dir = PathBuf::from(std::env::var_os("LOCALAPPDATA").unwrap());
    assert!(dir.is_absolute() && dir.join(".orchard-qa").is_file());
    let phase = std::env::var("ORCHARD_QA_PHASE").unwrap();
    slint::platform::set_platform(Box::new(TestingBackend::new(TestingBackendOptions {
        threading: true,
        mock_time: false,
        renderer_name: Some("software".into()),
    })))
    .unwrap();
    let rt = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .worker_threads(2)
        .build()
        .unwrap();
    let w = Orchard::new().unwrap();
    let app = start(&w, rt.handle());
    w.window().set_size(slint::LogicalSize::new(1256., 780.));
    w.show().unwrap();
    slint::spawn_local(async move {
        scenario(&w, &app, &dir, &phase).await;
        slint::quit_event_loop().unwrap();
    })
    .unwrap();
    slint::run_event_loop_until_quit().unwrap();
}
