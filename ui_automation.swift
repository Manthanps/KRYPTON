import Foundation
import ApplicationServices

// Recursively search AX tree for a button whose title matches any keyword
func findButtonByKeywords(_ element: AXUIElement, keywords: [String], depth: Int = 0, maxDepth: Int = 6) -> AXUIElement? {
    if depth > maxDepth {
        return nil
    }

    var role: CFTypeRef?
    AXUIElementCopyAttributeValue(element, kAXRoleAttribute as CFString, &role)
    let roleStr = role as? String ?? ""

    if roleStr == kAXButtonRole as String {
        var title: CFTypeRef?
        AXUIElementCopyAttributeValue(element, kAXTitleAttribute as CFString, &title)
        let titleStr = (title as? String ?? "").lowercased()
        for kw in keywords {
            if titleStr.contains(kw.lowercased()) {
                return element
            }
        }
    }

    var children: CFTypeRef?
    AXUIElementCopyAttributeValue(element, kAXChildrenAttribute as CFString, &children)
    if let childrenArr = children as? [AXUIElement] {
        for child in childrenArr {
            if let found = findButtonByKeywords(child, keywords: keywords, depth: depth + 1, maxDepth: maxDepth) {
                return found
            }
        }
    }
    return nil
}

// Click an AX element (button)
func clickAXElement(_ element: AXUIElement) -> Bool {
    let res = AXUIElementPerformAction(element, kAXPressAction as CFString)
    return res == .success
}

// Get focused application AX element
func focusedApplication() -> AXUIElement? {
    let systemWide = AXUIElementCreateSystemWide()
    var app: CFTypeRef?
    let res = AXUIElementCopyAttributeValue(systemWide, kAXFocusedApplicationAttribute as CFString, &app)
    if res != .success {
        return nil
    }
    return (app as? AXUIElement)
}
