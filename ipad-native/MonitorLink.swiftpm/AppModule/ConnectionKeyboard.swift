import SwiftUI
import UIKit

enum ConnectionInputField: String, Identifiable {
    case address, code
    var id: String { rawValue }
}

/// A visible in-app keyboard also works when Playgrounds or a hardware
/// keyboard prevents iPadOS from presenting its software keyboard.
struct ConnectionKeyboard: View {
    let title: String
    @Binding var text: String
    let numeric: Bool
    @Environment(\.dismiss) private var dismiss

    private var rows: [[String]] {
        numeric
            ? [["1", "2", "3"], ["4", "5", "6"], ["7", "8", "9"], ["Очистить", "0", "⌫"]]
            : [Array("1234567890").map(String.init), Array("qwertyuiop").map(String.init),
               Array("asdfghjkl").map(String.init), Array("zxcvbnm").map(String.init),
               [":", "/", ".", "-", "_", "⌫"]]
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 16) {
                    ScrollView(.horizontal) {
                        Text(text.isEmpty ? (numeric ? "Введите 6 цифр" : "http://192.168.1.10:8765") : text)
                            .font(.system(size: 24, design: .monospaced))
                            .foregroundStyle(text.isEmpty ? Color.secondary : Color.primary)
                            .padding(16)
                            .textSelection(.enabled)
                    }
                    .background(Color(uiColor: .secondarySystemBackground))
                    .clipShape(RoundedRectangle(cornerRadius: 12))
                    HStack {
                        Button("Вставить") {
                            if let value = UIPasteboard.general.string { replace(value) }
                        }
                        Spacer()
                        if !numeric {
                            Button("http://") { text = "http://" }
                            Button(":8765") { if !text.hasSuffix(":8765") { text += ":8765" } }
                        }
                        Button("Очистить") { text = "" }
                    }
                    .buttonStyle(.bordered)
                    ForEach(rows.indices, id: \.self) { row in
                        HStack(spacing: 6) {
                            ForEach(rows[row], id: \.self) { key in
                                Button { press(key) } label: {
                                    Text(key)
                                        .font(.system(size: numeric ? 24 : 21))
                                        .frame(maxWidth: .infinity, minHeight: 48)
                                        .contentShape(Rectangle())
                                }
                                .buttonStyle(.bordered)
                                .accessibilityLabel(key == "⌫" ? "Удалить символ" : key)
                            }
                        }
                    }
                    Button("Готово") { dismiss() }
                        .buttonStyle(.borderedProminent)
                        .controlSize(.large)
                }
                .padding(20)
                .frame(maxWidth: 760)
                .frame(maxWidth: .infinity)
            }
            .navigationTitle(title)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("Готово") { dismiss() } } }
        }
        .preferredColorScheme(.dark)
    }

    private func press(_ key: String) {
        if key == "⌫" { if !text.isEmpty { text.removeLast() }; return }
        if key == "Очистить" { text = ""; return }
        if !numeric || text.count < 6 { text += key }
    }

    private func replace(_ value: String) {
        text = numeric ? String(value.filter { $0.isASCII && $0.isNumber }.prefix(6))
                       : value.trimmingCharacters(in: .whitespacesAndNewlines)
    }
}
