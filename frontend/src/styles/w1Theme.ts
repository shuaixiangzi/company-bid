/** Shared warm paper editorial theme matching CSS variables in main.css.
 *
 * Explicitly specifies light `Bg` / `BgHover` / `Border` / `BorderHover` / `Text`
 * semantic tokens because Ant Design Vue 4's HSV palette generator derives muddy
 * mid-dark backgrounds from low-value editorial ink seeds (e.g. `#1f5f5b`, `#226644`).
 */
export const w1Theme = {
  token: {
    colorPrimary: '#c2532d',
    colorPrimaryHover: '#a64120',
    colorPrimaryActive: '#9e3e1d',
    colorPrimaryBg: '#fcf0eb',
    colorPrimaryBgHover: '#f9e3d8',
    colorPrimaryBorder: '#f1c9ba',
    colorPrimaryBorderHover: '#e4a992',
    colorPrimaryText: '#9e3e1d',
    colorPrimaryTextHover: '#a64120',
    colorPrimaryTextActive: '#823116',

    colorLink: '#c2532d',
    colorLinkHover: '#a64120',
    colorLinkActive: '#9e3e1d',

    colorBgContainer: '#fffdf9',
    colorBgElevated: '#fffdf9',
    colorBgLayout: '#f5f1ea',
    colorBgContainerDisabled: '#f5f1ea',
    colorFillAlter: '#faf6f0',
    colorFillSecondary: '#f2ece1',
    colorFillTertiary: '#f6f1e8',
    colorFillQuaternary: '#faf6f0',
    controlItemBgHover: '#f5f0e7',
    controlItemBgActive: '#fcf0eb',
    controlItemBgActiveHover: '#f9e3d8',

    colorBorder: '#e5ddd0',
    colorBorderSecondary: '#ebe3d7',
    colorText: '#241b14',
    colorTextSecondary: '#52453a',
    colorTextTertiary: '#847566',
    colorTextQuaternary: '#b0a293',
    colorTextDisabled: '#a19383',

    colorSuccess: '#226644',
    colorSuccessHover: '#2d7d55',
    colorSuccessActive: '#194f34',
    colorSuccessBg: '#eef7f1',
    colorSuccessBgHover: '#e1f1e7',
    colorSuccessBorder: '#bce2cb',
    colorSuccessBorderHover: '#91cfa9',
    colorSuccessText: '#226644',
    colorSuccessTextHover: '#2d7d55',
    colorSuccessTextActive: '#194f34',

    colorWarning: '#a35508',
    colorWarningHover: '#b86512',
    colorWarningActive: '#854406',
    colorWarningBg: '#fef7ea',
    colorWarningBgHover: '#fcefd6',
    colorWarningBorder: '#f4d8a4',
    colorWarningBorderHover: '#e9be72',
    colorWarningText: '#a35508',
    colorWarningTextHover: '#b86512',
    colorWarningTextActive: '#854406',

    colorError: '#b42318',
    colorErrorHover: '#c93428',
    colorErrorActive: '#911b12',
    colorErrorBg: '#fdf2f1',
    colorErrorBgHover: '#fbe4e2',
    colorErrorBorder: '#f5c6c2',
    colorErrorBorderHover: '#eb9d96',
    colorErrorText: '#b42318',
    colorErrorTextHover: '#c93428',
    colorErrorTextActive: '#911b12',

    colorInfo: '#1f5f5b',
    colorInfoHover: '#2a7570',
    colorInfoActive: '#174a47',
    colorInfoBg: '#f1f6f5',
    colorInfoBgHover: '#e2eeec',
    colorInfoBorder: '#bcdad6',
    colorInfoBorderHover: '#91c3bc',
    colorInfoText: '#1f5f5b',
    colorInfoTextHover: '#2a7570',
    colorInfoTextActive: '#174a47',

    borderRadius: 9,
    borderRadiusLG: 14,
    borderRadiusSM: 7,
    fontFamily:
      "'HarmonyOS Sans SC', 'PingFang SC', 'Microsoft YaHei UI', 'Hiragino Sans GB', 'Noto Sans SC', system-ui, -apple-system, sans-serif",
    fontSize: 13.5,
  },
  components: {
    Alert: {
      colorInfoBg: '#f1f6f5',
      colorInfoBorder: '#bcdad6',
      colorSuccessBg: '#eef7f1',
      colorSuccessBorder: '#bce2cb',
      colorWarningBg: '#fef7ea',
      colorWarningBorder: '#f4d8a4',
      colorErrorBg: '#fdf2f1',
      colorErrorBorder: '#f5c6c2',
    },
    Tag: {
      defaultBg: '#f5f0e7',
      defaultColor: '#52453a',
      colorInfoBg: '#f1f6f5',
      colorInfoBorder: '#bcdad6',
      colorSuccessBg: '#eef7f1',
      colorSuccessBorder: '#bce2cb',
      colorWarningBg: '#fef7ea',
      colorWarningBorder: '#f4d8a4',
      colorErrorBg: '#fdf2f1',
      colorErrorBorder: '#f5c6c2',
    },
    Segmented: {
      trackBg: '#ece4d7',
      itemColor: '#52453a',
      itemHoverColor: '#241b14',
      itemHoverBg: 'rgba(36, 27, 20, 0.06)',
      itemSelectedBg: '#fffdf9',
      itemSelectedColor: '#241b14',
    },
    Checkbox: {
      colorBorder: '#b5a594',
    },
    Radio: {
      colorBorder: '#b5a594',
    },
    Select: {
      colorBorder: '#d3c7b6',
    },
    DatePicker: {
      colorBorder: '#d3c7b6',
    },
    Input: {
      colorBorder: '#d3c7b6',
      colorPrimaryHover: '#b0a293',
    },
    InputNumber: {
      colorBorder: '#d3c7b6',
      colorPrimaryHover: '#b0a293',
    },
    Slider: {
      colorPrimaryBorder: '#c2532d',
      colorPrimaryBorderHover: '#a64120',
    },
    Collapse: {
      colorBorder: '#e5ddd0',
      colorBgContainer: '#fffdf9',
      colorFillAlter: '#faf6f0',
    },
    Tabs: {
      colorPrimary: '#c2532d',
      colorPrimaryHover: '#a64120',
      colorPrimaryActive: '#9e3e1d',
    },
    Pagination: {
      colorBgContainer: '#fffdf9',
    },
  },
};
