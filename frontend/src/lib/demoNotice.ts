/** 本站不是正式服務的聲明：頁首橫幅和「投保」按鈕的彈窗共用同一段文字。 */
export const DEMO_NOTICE = "此為AI商務應用開發班團隊專題非正式服務，基於教育訓練使用。";

/** 頁首橫幅目前的高度（px）。橫幅固定在視窗上緣，用視窗座標判斷捲動位置時要扣掉它。 */
export const bannerHeight = () => document.getElementById("demo-banner")?.offsetHeight ?? 0;
