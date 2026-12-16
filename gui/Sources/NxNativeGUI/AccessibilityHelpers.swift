import AppKit
import SwiftUI

/// Icon-only button that enforces a programmatic VoiceOver label while hiding the decorative symbol
/// and preserving optional pointer tooltips.
struct AccessibleIconButton: View {
    let systemImage: String
    let accessibilityLabel: String
    var help: String? = nil
    var role: ButtonRole? = nil
    var font: Font? = nil
    let action: () -> Void

    var body: some View {
        let button = Button(role: role, action: action) {
            Image(systemName: systemImage)
                .font(font)
                .accessibilityHidden(true)
        }
        .accessibilityLabel(accessibilityLabel)

        if let help {
            button.help(help)
        } else {
            button
        }
    }
}

/// Path-picking form row that programmatically associates its row title with both the text field
/// and the adjacent "Choose…" button while preserving configurable layout widths and typography.
struct AccessiblePathRow<Trailing: View>: View {
    let title: String
    let placeholder: String
    @Binding var text: String
    var labelWidth: CGFloat = 120
    var labelFont: Font? = .subheadline
    var labelColor: Color? = nil
    var spacing: CGFloat? = 10
    var onSubmit: (() -> Void)? = nil
    let onChoose: () -> Void
    @ViewBuilder let trailing: () -> Trailing

    init(
        title: String,
        placeholder: String,
        text: Binding<String>,
        labelWidth: CGFloat = 120,
        labelFont: Font? = .subheadline,
        labelColor: Color? = nil,
        spacing: CGFloat? = 10,
        onSubmit: (() -> Void)? = nil,
        onChoose: @escaping () -> Void,
        @ViewBuilder trailing: @escaping () -> Trailing
    ) {
        self.title = title
        self.placeholder = placeholder
        self._text = text
        self.labelWidth = labelWidth
        self.labelFont = labelFont
        self.labelColor = labelColor
        self.spacing = spacing
        self.onSubmit = onSubmit
        self.onChoose = onChoose
        self.trailing = trailing
    }

    var body: some View {
        HStack(spacing: spacing) {
            labelView
                .frame(width: labelWidth, alignment: .leading)
            TextField(placeholder, text: $text)
                .textFieldStyle(.roundedBorder)
                .accessibilityLabel(title)
                .onSubmit { onSubmit?() }
            Button("Choose…", action: onChoose)
                .accessibilityLabel("Choose \(title)")
            trailing()
        }
    }

    @ViewBuilder
    private var labelView: some View {
        if let labelColor {
            Text(title)
                .font(labelFont)
                .foregroundStyle(labelColor)
        } else {
            Text(title)
                .font(labelFont)
        }
    }
}

extension AccessiblePathRow where Trailing == EmptyView {
    init(
        title: String,
        placeholder: String,
        text: Binding<String>,
        labelWidth: CGFloat = 120,
        labelFont: Font? = .subheadline,
        labelColor: Color? = nil,
        spacing: CGFloat? = 10,
        onSubmit: (() -> Void)? = nil,
        onChoose: @escaping () -> Void
    ) {
        self.init(
            title: title,
            placeholder: placeholder,
            text: text,
            labelWidth: labelWidth,
            labelFont: labelFont,
            labelColor: labelColor,
            spacing: spacing,
            onSubmit: onSubmit,
            onChoose: onChoose,
            trailing: { EmptyView() }
        )
    }
}

/// Labeled form input row that programmatically names its text field from the row title.
struct AccessibleFieldRow<Trailing: View>: View {
    let title: String
    let placeholder: String
    @Binding var text: String
    var showLabel: Bool = true
    var labelWidth: CGFloat = 150
    var labelFont: Font? = nil
    var fieldFont: Font? = nil
    var spacing: CGFloat? = nil
    var onSubmit: (() -> Void)? = nil
    @ViewBuilder let trailing: () -> Trailing

    init(
        title: String,
        placeholder: String,
        text: Binding<String>,
        showLabel: Bool = true,
        labelWidth: CGFloat = 150,
        labelFont: Font? = nil,
        fieldFont: Font? = nil,
        spacing: CGFloat? = nil,
        onSubmit: (() -> Void)? = nil,
        @ViewBuilder trailing: @escaping () -> Trailing
    ) {
        self.title = title
        self.placeholder = placeholder
        self._text = text
        self.showLabel = showLabel
        self.labelWidth = labelWidth
        self.labelFont = labelFont
        self.fieldFont = fieldFont
        self.spacing = spacing
        self.onSubmit = onSubmit
        self.trailing = trailing
    }

    var body: some View {
        HStack(spacing: spacing) {
            if showLabel {
                Text(title)
                    .font(labelFont)
                    .frame(width: labelWidth, alignment: .leading)
            }
            TextField(placeholder, text: $text)
                .textFieldStyle(.roundedBorder)
                .font(fieldFont)
                .accessibilityLabel(title)
                .onSubmit { onSubmit?() }
            trailing()
        }
    }
}

extension AccessibleFieldRow where Trailing == EmptyView {
    init(
        title: String,
        placeholder: String,
        text: Binding<String>,
        showLabel: Bool = true,
        labelWidth: CGFloat = 150,
        labelFont: Font? = nil,
        fieldFont: Font? = nil,
        spacing: CGFloat? = nil,
        onSubmit: (() -> Void)? = nil
    ) {
        self.init(
            title: title,
            placeholder: placeholder,
            text: text,
            showLabel: showLabel,
            labelWidth: labelWidth,
            labelFont: labelFont,
            fieldFont: fieldFont,
            spacing: spacing,
            onSubmit: onSubmit,
            trailing: { EmptyView() }
        )
    }
}

/// Posts live VoiceOver announcements without moving keyboard focus.
@MainActor
enum AccessibilityAnnouncer {
    static func announce(
        _ message: String,
        priority: NSAccessibilityPriorityLevel = .medium
    ) {
        let trimmed = message.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, let app = NSApp else { return }
        let element: Any = app.mainWindow ?? app
        let userInfo: [NSAccessibility.NotificationUserInfoKey: Any] = [
            .announcement: trimmed,
            .priority: priority.rawValue
        ]
        NSAccessibility.post(
            element: element,
            notification: .announcementRequested,
            userInfo: userInfo
        )
    }
}
