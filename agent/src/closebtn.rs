//! Finding a save prompt in a UI Automation tree and choosing its "don't save" button. Pure over
//! the JSON `/ui/tree` serves, so it is tested against a tree dumped from real Notepad.
use serde_json::Value;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Button {
    pub role: String,
    pub name: String,
    pub id: String,
}

/// A prompt: its title and the buttons on it.
#[derive(Debug, PartialEq, Eq)]
pub struct Dialog {
    pub title: String,
    pub buttons: Vec<Button>,
}

fn text<'a>(n: &'a Value, key: &str) -> &'a str {
    n[key].as_str().unwrap_or("")
}

fn kids(n: &Value) -> &[Value] {
    n["children"].as_array().map_or(&[], Vec::as_slice)
}

fn buttons(n: &Value, out: &mut Vec<Button>) {
    if n["offscreen"].as_bool() == Some(true) {
        return;
    }
    if text(n, "role") == "Button" {
        out.push(Button {
            role: "Button".into(),
            name: text(n, "name").into(),
            id: text(n, "id").into(),
        });
    }
    kids(n).iter().for_each(|c| buttons(c, out));
}

fn collect(n: &Value, out: &mut Vec<Dialog>) {
    if n["offscreen"].as_bool() == Some(true) {
        return;
    }
    if text(n, "role") == "Window" {
        let mut b = Vec::new();
        buttons(n, &mut b);
        if !b.is_empty() {
            out.push(Dialog {
                title: text(n, "name").into(),
                buttons: b,
            });
            return;
        }
    }
    kids(n).iter().for_each(|c| collect(c, out));
}

/// Prompts drawn inside a window (WinUI ContentDialog, in-app popups): on-screen `Window`
/// nodes below the root that carry buttons. The window's ordinary toolbar buttons don't count.
pub fn inside(tree: &Value) -> Vec<Dialog> {
    let mut out = Vec::new();
    kids(tree).iter().for_each(|c| collect(c, &mut out));
    out
}

/// AutomationIds first, because they don't change with the display language: WinUI
/// ContentDialog `SecondaryButton`, Win32 `CommandButton_7` / `7` (IDNO); then names.
pub fn pick_discard(buttons: &[Button]) -> Option<usize> {
    const IDS: [&str; 3] = ["SecondaryButton", "CommandButton_7", "7"];
    const NAMES: [&str; 9] = [
        "don't save",
        "nicht speichern",
        "no",
        "close without saving",
        "discard",
        "discard changes",
        "without saving",
        "do not save",
        "don't save changes",
    ];
    let norm = |s: &str| s.replace('\u{2019}', "'").to_lowercase();
    let find = |keep: &dyn Fn(&Button, &str) -> bool, keys: &[&str]| {
        keys.iter().find_map(|k| {
            buttons
                .iter()
                .position(|b| b.role == "Button" && keep(b, k))
        })
    };
    find(&|b, k| b.id == k, &IDS).or_else(|| find(&|b, k| norm(&b.name) == k, &NAMES))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn b(name: &str, id: &str) -> Button {
        Button {
            role: "Button".into(),
            name: name.into(),
            id: id.into(),
        }
    }

    fn notepad() -> Value {
        serde_json::from_str(include_str!("../tests/fixtures/notepad_save_dialog.json")).unwrap()
    }

    #[test]
    fn finds_notepads_save_prompt_inside_its_window() {
        let d = inside(&notepad());
        assert_eq!(d.len(), 1);
        assert_eq!(d[0].title, "Notepad");
        let names: Vec<&str> = d[0].buttons.iter().map(|x| x.name.as_str()).collect();
        assert_eq!(names, ["Save", "Don't save", "Cancel"]);
        assert_eq!(pick_discard(&d[0].buttons), Some(1));
    }

    fn strip_dialog(n: &mut Value) {
        if let Some(c) = n["children"].as_array_mut() {
            c.retain(|k| !(k["role"] == "Window" && k["name"] == "Notepad"));
            c.iter_mut().for_each(strip_dialog);
        }
    }

    #[test]
    fn notepads_own_buttons_are_not_a_prompt() {
        let mut tree = notepad();
        strip_dialog(&mut tree);
        assert!(inside(&tree).is_empty());
    }

    #[test]
    fn ids_beat_names_and_names_cover_other_languages() {
        let by_id = [
            b("Yes", "6"),
            b("Speichern", "SecondaryButton"),
            b("Nein", "7"),
        ];
        assert_eq!(pick_discard(&by_id), Some(1));
        assert_eq!(pick_discard(&[b("Save", "6"), b("Nein", "7")]), Some(1));
        assert_eq!(
            pick_discard(&[b("Save", ""), b("Don\u{2019}t Save", "")]),
            Some(1)
        );
        assert_eq!(
            pick_discard(&[b("Speichern", ""), b("Nicht speichern", "")]),
            Some(1)
        );
        assert_eq!(
            pick_discard(&[b("Yes", ""), b("No", ""), b("Cancel", "")]),
            Some(1)
        );
        assert_eq!(pick_discard(&[b("Save", "P"), b("Cancel", "C")]), None);
        assert_eq!(pick_discard(&[]), None);
    }

    #[test]
    fn a_linux_prompt_picks_close_without_saving() {
        let buttons = [
            b("Cancel", ""),
            b("Save As\u{2026}", ""),
            b("Close without Saving", ""),
        ];
        assert_eq!(pick_discard(&buttons), Some(2));
    }

    #[test]
    fn discard_names_are_case_insensitive() {
        for n in [
            "Close Without Saving",
            "Discard",
            "DISCARD CHANGES",
            "Without Saving",
        ] {
            assert_eq!(
                pick_discard(&[b("Save", ""), b(n, ""), b("Cancel", "")]),
                Some(1),
                "{n}"
            );
        }
        assert_eq!(pick_discard(&[b("Save As", ""), b("Cancel", "")]), None);
    }

    #[test]
    fn only_buttons_are_picked() {
        let t = Button {
            role: "Text".into(),
            name: "No".into(),
            id: "7".into(),
        };
        assert_eq!(pick_discard(&[t]), None);
    }
}
