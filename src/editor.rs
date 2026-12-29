//! Presentation helpers for the shared event and reminder editor.

use crate::calendar::LISTS;
use chrono::NaiveTime;
use slint::{Model, ModelRc, SharedString, VecModel};

pub fn duration_label(start: SharedString, finish: SharedString) -> SharedString {
    let parse = |s: &str| {
        let s = s.trim();
        NaiveTime::parse_from_str(s, "%H:%M")
            .ok()
            .filter(|_| s.len() == 5)
    };
    let (Some(start), Some(end)) = (parse(&start), parse(&finish)) else {
        return "请检查时间".into();
    };
    let minutes = (end - start).num_minutes();
    if minutes <= 0 {
        return "结束须晚于开始".into();
    }
    match (minutes / 60, minutes % 60) {
        (0, m) => format!("{m} 分钟"),
        (h, 0) => format!("{h} 小时"),
        (h, m) => format!("{h} 小时 {m} 分"),
    }
    .into()
}

// Keep the original target order. The displayed labels never identify a write.
pub fn save_choices(remote: ModelRc<SharedString>, include_cloud: bool) -> ModelRc<SharedString> {
    let mut labels: Vec<SharedString> = LISTS
        .iter()
        .map(|name| format!("本机 · {name}").into())
        .collect();
    if include_cloud {
        if remote.row_count() == 0 {
            // Keep the cloud selection visible. The caller disables submission.
            labels.push("iCloud · 暂无可写目标".into());
        } else {
            labels.extend(
                remote
                    .iter()
                    .map(|name| SharedString::from(format!("iCloud · {name}"))),
            );
        }
    }
    ModelRc::new(VecModel::from(labels))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn duration_is_same_day_only() {
        let label = |finish: &str| duration_label("09:20".into(), finish.into());
        assert_eq!(label("09:35"), "15 分钟");
        assert_eq!(label("10:20"), "1 小时");
        assert_eq!(label("10:50"), "1 小时 30 分");
        assert_eq!(label("09:20"), "结束须晚于开始");
        assert_eq!(label("00:00"), "结束须晚于开始");
        assert_eq!(label("25:10"), "请检查时间");
        assert_eq!(label("9:25"), "请检查时间");
    }

    #[test]
    fn target_order_and_source_survive_matching_display_names() {
        let remote: ModelRc<SharedString> =
            ModelRc::new(VecModel::from(vec!["工作".into(), "个人".into()]));
        let options = save_choices(remote.clone(), true);
        assert_eq!(options.row_data(1).unwrap(), "本机 · 工作");
        assert_eq!(options.row_data(LISTS.len()).unwrap(), "iCloud · 工作");
        assert_eq!(options.row_data(LISTS.len() + 1).unwrap(), "iCloud · 个人");
        assert_eq!(save_choices(remote, false).row_count(), LISTS.len());
        assert_eq!(
            save_choices(ModelRc::default(), true)
                .row_data(LISTS.len())
                .unwrap(),
            "iCloud · 暂无可写目标"
        );
    }
}
