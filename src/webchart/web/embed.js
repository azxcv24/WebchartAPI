// iframe 임베드 페이지(/embed/{chart_id}?token=...)의 시작 코드.
// 임베드 토큰으로 보기 전용 세션을 만들고 WebChart를 붙인다. API 키는 쓰지 않는다.
import { WebChart } from "./webchart.js";

const container = document.getElementById("chart");
const chartId = location.pathname.split("/").filter(Boolean).pop();
const token = new URLSearchParams(location.search).get("token") || undefined;

function notice(text) {
  container.textContent = text;
  container.style.padding = "1em";
}

async function start() {
  const query = token ? `?token=${encodeURIComponent(token)}` : "";
  const response = await fetch(`/api/v1/charts/${encodeURIComponent(chartId)}/embed-session${query}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      width_px: Math.max(64, Math.round(container.clientWidth || 1200)),
      dpr: [4, 2, 1].find((d) => window.devicePixelRatio >= d) || 1,
    }),
  });
  if (!response.ok) {
    notice(response.status === 401 || response.status === 403
      ? "차트를 볼 수 없다: 임베드 토큰이 없거나 만료·폐기됐다."
      : `차트를 열지 못했다 (${response.status}).`);
    return;
  }
  const session = await response.json();
  if (session.title) document.title = session.title;
  const chart = new WebChart(container, {
    sessionId: session.session_id, embedToken: token, domain: session.domain,
  });
  chart.onClosed = () => notice("차트 연결이 끊겼다: 임베드 토큰이 만료·폐기됐다.");
}

start().catch((error) => notice(`차트를 열지 못했다: ${error}`));
