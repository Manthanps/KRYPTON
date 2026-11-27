# macOS Automation Project (Swift + Python)

## Overview
This project combines a Swift controller (Vision OCR + UI Automation) with a Python OCR fallback.

## Folder Structure
```
automation_project/
├── swift_controller.swift
├── vision_ocr.swift
├── ui_automation.swift
├── python_ocr.py
├── screenshots/
└── README.md
```

## How to Run
From inside `automation_project/`:

```bash
swift swift_controller.swift
```

The controller will re-invoke Swift with the other files under the hood.

## Permissions Required
Enable both:

1. **Accessibility**
System Settings → Privacy & Security → Accessibility
- Allow Terminal (or the app running `swift`)

2. **Screen Recording**
System Settings → Privacy & Security → Screen Recording
- Allow Terminal (or the app running `swift`)

## Python Dependencies
```bash
python3 -m pip install pytesseract pillow
```
Also install Tesseract OCR:
```bash
brew install tesseract
```

## Example Workflow
The Swift controller:
1. Launches Safari
2. Captures the screen
3. Runs Vision OCR (fallback to Python if low confidence)
4. Searches for keywords: Login, Submit, Next, Cancel
5. Uses Accessibility to click the matching button

## Notes
- OCR confidence is controlled by `minConfidence` in `swift_controller.swift`.
- UI automation works best if the target app is frontmost.
