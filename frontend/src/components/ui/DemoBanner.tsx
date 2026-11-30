import { DEMO_NOTICE } from "../../lib/demoNotice";

/**
 * 每一頁最上方的聲明橫幅，捲動時固定在視窗上緣。高度是 `--banner-h`（styles.css）：
 * 其他固定在上方的區塊用同一個變數往下讓位。
 */
export function DemoBanner() {
  return (
    <div
      id="demo-banner"
      data-testid="demo-banner"
      role="note"
      className="sticky top-0 z-20 flex h-(--banner-h) items-center justify-center border-b border-sun bg-sun-soft px-3 text-center font-ui text-[13px] leading-5 font-bold text-warn-ink sm:text-sm"
    >
      <p className="m-0">{DEMO_NOTICE}</p>
    </div>
  );
}
