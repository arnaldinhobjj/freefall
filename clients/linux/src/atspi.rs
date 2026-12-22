//! AT-SPI accessibles to the core's normalized nodes. Pure: the real backend
//! walks the target application's accessible tree over D-Bus (only the
//! application whose pid is the bound target) and hands the fields here.

use freefall_client_core::privacy::{AxNode, TargetBinding};

/// AtspiRole of protected text (atspi-constants.h).
pub const ROLE_PASSWORD_TEXT: u32 = 40;

/// AT-SPI role to a normalized role. The second value is true for protected
/// text, which is never listed.
///
/// `id` is Accessible.GetRole, the AtspiRole number. It decides: toolkits do
/// not agree on GetRoleName. For a password field Qt answers "text" and GTK 4
/// "text box", and only GetRole says it is a password. `name` (GetRoleName)
/// is the fallback for other numbers. A text entry known by name alone could
/// be a password field, so it counts as protected.
pub fn role(id: u32, name: &str) -> (&'static str, bool) {
    if id == ROLE_PASSWORD_TEXT || name == "password text" {
        return ("field", true);
    }
    let by_id = match id {
        43 | 62 | 129 => "button",         // button, toggle button, push button menu
        60 | 61 | 77 | 79 => "field",      // terminal, text, editbar, entry
        88 => "link",                      // link
        37 => "tab",                       // page tab
        8 | 35 | 45 => "menuitem",         // check menu item, menu item, radio menu item
        56 => "cell",                      // table cell
        32 | 90 | 91 => "row",             // list item, table row, tree item
        7 | 130 => "checkbox",             // check box, switch
        44 => "radio",                     // radio button
        11 => "combobox",                  // combo box
        51 | 52 => "slider",               // slider, spin button
        29 | 73 | 81 | 83 | 116 => "text", // label, paragraph, caption, heading, static
        26 | 27 => "image",                // icon, image
        16 | 23 | 69 => "window",          // dialog, frame, window
        _ => "",
    };
    if !by_id.is_empty() {
        return (by_id, false);
    }
    match name {
        "push button" | "toggle button" | "button" => ("button", false),
        "text" | "text box" | "entry" | "editbar" | "terminal" => ("field", true),
        "link" => ("link", false),
        "page tab" => ("tab", false),
        "menu item" | "check menu item" | "radio menu item" => ("menuitem", false),
        "table cell" => ("cell", false),
        "list item" | "table row" | "tree item" => ("row", false),
        "check box" => ("checkbox", false),
        "radio button" => ("radio", false),
        "combo box" => ("combobox", false),
        "slider" | "spin button" => ("slider", false),
        "label" | "static" | "paragraph" | "heading" | "caption" => ("text", false),
        "image" | "icon" => ("image", false),
        "frame" | "window" | "dialog" => ("window", false),
        _ => ("group", false),
    }
}

#[derive(Debug, Clone, Default)]
pub struct Accessible {
    /// Accessible.GetRole. Needed to tell a password field from a text field.
    pub role_id: u32,
    /// Accessible.GetRoleName.
    pub role_name: String,
    pub name: String,
    pub description: String,
    /// Text interface contents; never read for protected text.
    pub text: Option<String>,
    /// STATE_ENABLED / STATE_SENSITIVE.
    pub enabled: bool,
    /// Component.GetExtents mapped to frame pixels by the backend.
    pub rect: [i64; 4],
    pub children: Vec<Accessible>,
}

/// Every accessible of one application shares its process, so the backend
/// passes the application's binding (D-Bus connection pid plus /proc start
/// time); the tree of any other application is never walked.
pub fn to_ax(a: &Accessible, app: TargetBinding) -> AxNode {
    let (role, secure) = role(a.role_id, &a.role_name);
    let some = |s: &str| (!s.trim().is_empty()).then(|| s.to_string());
    AxNode {
        role: role.to_string(),
        title: some(&a.name),
        label: some(&a.description),
        placeholder: None,
        id: None,
        value: if secure { None } else { a.text.clone() },
        enabled: a.enabled,
        secure,
        owner: Some(app),
        rect: a.rect,
        children: if secure { Vec::new() } else { a.children.iter().map(|c| to_ax(c, app)).collect() },
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use freefall_client_core::privacy::element_table;

    #[test]
    fn protected_text_is_never_listed() {
        let app = TargetBinding { pid: 3, start_time: 4 };
        let acc = |id, role: &str, name: &str, rect| Accessible {
            role_id: id,
            role_name: role.into(),
            name: name.into(),
            enabled: true,
            rect,
            ..Default::default()
        };
        let mut pw = acc(40, "password text", "Password", [0, 30, 100, 20]);
        pw.text = Some("secret".into());
        let mut win = acc(23, "frame", "Login", [0, 0, 300, 200]);
        win.children = vec![acc(79, "entry", "User", [0, 0, 100, 20]), pw, acc(43, "push button", "Log in", [0, 60, 80, 20])];
        let node = to_ax(&win, app);
        assert!(node.children[1].secure && node.children[1].value.is_none());
        let (table, _) = element_table(&[node], app, [300, 200]);
        let names: Vec<_> = table.iter().map(|e| e.title.clone().unwrap()).collect();
        assert_eq!(names, ["User", "Log in"]);
        assert_eq!(role(0, "spin button"), ("slider", false));
        assert_eq!(role(0, "unknown thing"), ("group", false));
    }

    /// Qt (atspiadaptor.cpp) names a password QLineEdit "text", GTK 4
    /// (gtkatspicontext.c) names a GtkPasswordEntry "text box"; GetRole is 40.
    #[test]
    fn password_fields_with_an_ordinary_role_name_are_protected() {
        let app = TargetBinding { pid: 3, start_time: 4 };
        for name in ["text", "text box"] {
            let field = |role_id| Accessible {
                role_id,
                role_name: name.into(),
                name: "Password".into(),
                text: Some("secret".into()),
                enabled: true,
                rect: [0, 0, 100, 20],
                children: vec![Accessible { role_id: 43, name: "Show".into(), rect: [80, 0, 20, 20], ..Default::default() }],
                ..Default::default()
            };
            // 0: the backend could not read GetRole, so it may be a password.
            for id in [40, 0] {
                let node = to_ax(&field(id), app);
                assert!(node.secure && node.value.is_none() && node.children.is_empty(), "{name} {id}");
                assert!(element_table(&[node], app, [300, 200]).0.is_empty(), "{name} {id}");
            }
            // 61: ordinary text.
            assert_eq!(element_table(&[to_ax(&field(61), app)], app, [300, 200]).0[0].role, "field");
        }
    }

    #[test]
    fn gtk4_and_qt_role_names_do_not_hide_controls() {
        for (id, name, want) in [
            (7, "checkbox", "checkbox"),
            (44, "radio", "radio"),
            (37, "tab", "tab"),
            (8, "menu item checkbox", "menuitem"),
            (79, "search box", "field"),
            (56, "cell", "cell"),
            (90, "row", "row"),
            (52, "spin box", "slider"),
            (27, "graphic", "image"),
            (129, "button menu", "button"),
        ] {
            assert_eq!(role(id, name), (want, false), "{name}");
        }
    }
}
