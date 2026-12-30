// Help page: FAQ list, search and screenshot zoom (external file: the site's CSP allows no inline script)
{
const faqs=[
["Why is my broker's margin different?","The site estimates from the exchange's SPAN files. Brokers often add their own buffers or risk add-ons, and may use a different file of the day. Keep some spare money."],
["BOD or Latest: which should I use?","BOD is the day's first file, published before the market opens. Latest is the newest update. Compare both if margin jumped during the day."],
["What is SPAN margin vs exposure margin?","SPAN covers the worst one-day loss across 16 price and volatility scenarios. Exposure is an extra fixed % of contract value (2% for indices; stocks use NSE's daily rate)."],
["Why didn't my hedge reduce the margin?","A hedge only helps if it covers the worst case. If the worst case is a fall, a bought put helps and a bought call doesn't. Check the \"Worst case\" line on the margin card."],
["Is my data uploaded anywhere?","No. Everything runs in your browser, including CSV and screenshot imports. Positions are saved only in this browser."],
["Which files can I import?","A broker CSV with a trading symbol (e.g. NIFTY26DEC26000CE) and quantity, the site's template, or a screenshot of your positions. Check the review table (units or lots) before adding."],
["What are BOD positions?","Your positions at the start of the day. The delta view compares them with now. They're kept for today only, so set them each morning."],
["My delta changed but I didn't trade. Why?","Option deltas move with price and volatility. The delta view shows this as \"from deltas moving\", separate from your trades."],
["How is the F&O ban penalty calculated?","Futures-equivalent position (lots × delta) at the start vs now, both at NSE's 2 PM file deltas. If it grew or changed sign: 1% of increase × price, min ₹5,000, max ₹1,00,000 per stock per day, plus 18% GST."],
["I cut other contracts but still see a WARNING. Why?","A contract added today that increases delta is a violation by itself. Cut that contract, or add ones that reduce delta by at least as much."],
["Does \"Apply to calculator positions\" place orders?","No. It only updates the calculator. Place the trades with your broker."],
["Are prices and deltas live?","No. They come from the latest SPAN file and change when a new file is published."],
["What isn't counted in the position limit check?","Index futures, options that have expired and, for End of day, options expiring that day. It also leaves out the extra room NSE gives for cash and shares held, so a client shown over a limit may still be within theirs."],
["Can a client go over a position limit without trading?","Yes. Deltas and the index price move during the day, fastest near expiry. Check again after a big move."],
["What happens if a position limit is breached?","An end-of-day breach attracts an Additional Surveillance Deposit (ASD), blocked for a month. An intraday breach on an expiry day attracts 1.5 times the ASD. The site doesn't work out the ASD amount."],
["Where do the position limit deltas come from?","They're worked out with Black-Scholes, as in NSE circular NSE/SURV/70553, using the index price, repo rate, time to expiry and the previous trading day's volatility. If the day's first SPAN file is missing, the SPAN file's own deltas are used and the page says so."]
];
const esc=s=>s.replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
document.getElementById('faqlist').innerHTML=faqs.map(([q,a],i)=>`<details id="faq-${i+1}"><summary>${esc(q)}</summary><div class="a">${esc(a)}</div></details>`).join('');
const items=[...document.querySelectorAll('#faqlist details')],q=document.getElementById('q'),nores=document.getElementById('nores');
q.addEventListener('input',()=>{const t=q.value.trim().toLowerCase();let c=0;items.forEach(d=>{const hit=!t||d.textContent.toLowerCase().includes(t);d.hidden=!hit;d.open=!!t&&hit;if(hit)c++;});nores.style.display=c?'none':'block';});
const dlg=document.getElementById('zoom'),zimg=document.getElementById('zimg');
document.querySelectorAll('.shot img').forEach(im=>im.addEventListener('click',()=>{zimg.src=im.src;zimg.alt=im.alt;try{dlg.showModal()}catch(e){}}));
document.getElementById('zclose').addEventListener('click',()=>dlg.close());
dlg.addEventListener('click',e=>{if(e.target===dlg)dlg.close()});
}
