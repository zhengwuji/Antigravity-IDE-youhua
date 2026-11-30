# Billion Context Studio — DESIGN.md (Linear Precision Dark Specification)

> Adapted from `VoltAgent/awesome-design-md/design-md/linear/DESIGN.md` for the Google Antigravity Sidecar Console (`plugin/ui/dashboard.html`).

## 1. Visual Theme & Atmosphere
- **Aesthetic**: Ultra-minimalist, high-density engineering precision inspired by Linear. Calm near-black surfaces with a subtle cool blue cast (`#08090a`), separated by crisp `1px` hairline borders and restrained luminance steps rather than heavy drop shadows or loud gradients.
- **Iconography**: Replace decorative emojis in chrome with precision `14px` monochrome stroke SVG icons (`stroke-width="1.6"`, `stroke-linecap="round"`).
- **Zero Visual Drift**: Every surface, radius, border, font weight, and state transition strictly derives from the tokens below.

## 2. Color Palette & Surface Ladder

### Dark Mode (Default)
- **Canvas Base (Level 0)**: `#08090a` (near-black with subtle blue undertone; never `#000000`)
- **Panel Surface (Level 1 — Cards & Containers)**: `#0f1011`
- **Recessed Track / Inset Well**: `#121315`
- **Elevated Surface (Level 2 — Buttons, Dropdown Menus, Active Segmented Controls)**: `#191a1b`
- **Interactive Hover Surface (Level 3)**: `#28282c`
- **Border Hairline Primary**: `#23252a`
- **Border Interactive / Secondary**: `#34343a`
- **Border Strong / Active**: `#3e3e44`
- **Top Edge Specular Highlight**: `inset 0 1px 0 rgba(255, 255, 255, 0.045)`

### Text Luminance Hierarchy
- **Primary (Headings, Hero KPIs)**: `#f7f8f8`
- **Secondary (Body, Active Labels)**: `#d0d6e0`
- **Tertiary (Metadata, Subtitles, Inactive Controls)**: `#8a8f98`
- **Quaternary (Muted Captions, Disabled, Timestamps)**: `#62666d`

### Brand & Semantic Accents (Used Surgically)
- **Brand Indigo (Primary CTA / Focus Ring)**: `#5e6ad2`
- **Accent Violet (Active Indicators / Fresh Input Segment)**: `#7170ff`
- **Accent Hover**: `#828fff`
- **Semantic Healthy (Cache Hit / OK)**: `#34c77b` (muted tint `rgba(52, 199, 123, 0.12)`)
- **Semantic Info (Soft / Warm)**: `#56b6f6` (muted tint `rgba(86, 182, 246, 0.12)`)
- **Semantic Warning (High / Cooling)**: `#e5a00d` (muted tint `rgba(229, 160, 13, 0.13)`)
- **Semantic Danger (Urgent >=88% / Rescue / Cache Miss)**: `#e5484d` (muted tint `rgba(229, 72, 77, 0.14)`)

### Light Mode (`html[data-theme="light"]`)
- **Canvas**: `#f7f8fa` | **Surface**: `#ffffff` | **Elevated**: `#f1f2f5` | **Hover**: `#e6e8ee`
- **Borders**: `#e2e4e9` / `#cfd3dc` | **Text**: `#111318` / `#474d59` / `#727987`

## 3. Typography & Tracking
- **Sans Stack**: `"Inter Variable", "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei UI", sans-serif`
- **Mono Stack**: `"JetBrains Mono", "Cascadia Code", ui-monospace, SFMono-Regular, Consolas, monospace`
- **Numeric Discipline**: `font-variant-numeric: tabular-nums` on every percentage, token counter, speed, and TTL clock.
- **Linear Negative Tracking**:
  - Hero KPI (`26px`, weight `590–600`): `letter-spacing: -0.03em`
  - Card & Section Titles (`12.5px`, weight `550`): `letter-spacing: -0.012em`
  - Micro Labels (`11px`, weight `500`): `letter-spacing: 0.005em`

## 4. Spacing, Geometry & Elevation
- **Spacing Scale**: `4px`, `8px`, `12px`, `16px`
- **Border Radius**:
  - Badges / Tags / Micro-chips: `4px`
  - Buttons / Inputs / Segmented Controls: `6px`
  - Cards / Panels / Dropdown Menus: `8px` – `10px`
  - Status Dots / Progress Tracks / Toggle Switches: `9999px`
- **Elevation Rules**:
  - Cards sit flat on `#08090a` using `1px solid #23252a` + subtle top inner highlight — no murky drop shadows.
  - Only floating dropdown menus and toast notifications use a tight structural shadow (`0 12px 32px rgba(0, 0, 0, 0.55)`).
  - Keyboard/focus states use Linear's crisp `0 0 0 2px rgba(94, 106, 210, 0.35)` ring.

## 5. Component Contracts
1. **Top Command Bar**: Compact brand mark + model/session subtitle; right-aligned minimal status pills (`实时`, KV-Cache warmth & TTL, `抢救`).
2. **Hero Context Window Card (`上下文窗口`)**: Full-width card at top of grid — displays model window pill, accuracy badge (`实测`/`刚压缩`/`新会话`), health tag (`充裕`/`适中`/`偏高`/`告警`), bold percentage + exact `used / cap` & remaining headroom, crisp `6px` segmented track (`cached` + `fresh` + `88%` red threshold mark), and hairline-divided 3-column metrics strip (`缓存`, `本轮新增`, `速度 tok/s`).
3. **Secondary Telemetry Row**: KV-Cache 15-turn micro-bar chart & savings card + LSM Fold & Zero-LLM quick actions card (`生成续接点`, `折叠`, `蒸馏`).
4. **Command-Style Dropdown Navigator (`#navDropdown`)**: Zero horizontal scrollbars; crisp `1px` bordered trigger + keyboard-dismissible (`Esc`) dark floating menu with Linear indigo active checkmark.
5. **Interactive Controls**: Segmented selectors use `#121315` inset well with `#191a1b` active thumb + `#34343a` hairline ring; toggle switches are `32×18px` precision pills activating in Linear Indigo (`#5e6ad2`).
