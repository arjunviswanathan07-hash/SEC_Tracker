async function loadData() {
  try {
    const res = await fetch("http://127.0.0.1:8001/api/overview");
    const data = await res.json();

    console.log("DATA:", data);

    renderSummary(data);
    renderTable(data);

  } catch (err) {
    console.error("Error:", err);
  }
}

function renderSummary(data) {
  const totalBuy = data.reduce((sum, d) => sum + d.buyValue, 0);
  const signals = data.filter(d => d.hasBuySignal).length;

  document.getElementById("total-buy").textContent =
    `$${(totalBuy / 1e6).toFixed(2)}M`;

  document.getElementById("total-companies").textContent =
    data.length;

  document.getElementById("signals").textContent =
    signals;
}

function renderTable(data) {
  const container = document.getElementById("table");

  const sorted = [...data].sort((a, b) => b.buyValue - a.buyValue);

  container.innerHTML = sorted.map(c => {
    let type = "none";
    let label = "NONE";

    if (c.buyValue > 0) {
      type = "buy";
      label = "BUY";
    } else if (c.sellValue > 0) {
      type = "sell";
      label = "SELL";
    }

    return `
      <div class="row">
        <div>
          <strong>${c.ticker}</strong><br>
          ${c.companyName || ""}
        </div>

        <div class="${type}">
          ${label}
        </div>

        <div>
          Buy: $${(c.buyValue / 1e6).toFixed(2)}M<br>
          Sell: $${(c.sellValue / 1e6).toFixed(2)}M
        </div>

        <div>
          Buyers: ${c.numBuyers}
        </div>
      </div>
    `;
  }).join("");
}

loadData();