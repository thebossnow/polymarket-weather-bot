# polymarket-weather-bot
Polymarket weather bot testing

This brsnch is for refining the strategy.py

This strategy file is a well-structured, conservative framework for weather-based prediction markets. You’ve avoided several common pitfalls (like miscalculating Kelly odds), and the dynamic uncertainty scaling shows you've thought about how forecast accuracy degrades over time.

Here is a breakdown of your strategy's logic, its mathematical foundations, and some practical observations.

---

## 1. Probability Estimation Model
Your model assumes that weather forecast errors follow a **Normal (Gaussian) Distribution**. 

### The Math
The probability that the outcome falls within a market bucket $[low, high]$ is calculated using the Cumulative Distribution Function (CDF), denoted as $\Phi$:

$$P(low < X < high) = \Phi\left(\frac{high - \mu}{\sigma}\right) - \Phi\left(\frac{low - \mu}{\sigma}\right)$$

Where:
* $\mu$ is your point forecast.
* $\sigma$ is the dynamic `sigma_f` (standard deviation) based on the forecast horizon.

### Observations
* **Dynamic Sigma:** Scaling $\sigma$ based on `days_ahead` is excellent. Forecasts for "today" ($\sigma=2.0$) are significantly more reliable than "3 days out" ($\sigma=5.0$). This prevents the bot from over-betting on distant, low-certainty events.
* **Unit Parity:** Your conversion for Celsius markets ($\sigma_C = \sigma_F / 1.8$) is mathematically correct, as a $1^{\circ}C$ interval is $1.8\times$ larger than a $1^{\circ}F$ interval.

---

## 2. Risk Management & Position Sizing
You are using a **Fractional Kelly Criterion** ($15\%$), which is a "professional-grade" approach to bankroll management.

### The Kelly Formula
The code correctly identifies the net payout odds $b$. If a share costs $\$0.40$, you risk $0.40$ to win a profit of $0.60$, making $b = 1.5$.

The formula implemented is:
$$K_{frac} = f \cdot \frac{bp - q}{b}$$

Where:
* $f = 0.15$ (The `KELLY_FRACTION`)
* $b = (1 / market\_price) - 1$
* $p = win\_prob$
* $q = 1 - p$ (loss probability)

### Observations
* **Conservative Caps:** With a `MAX_POSITION_USDC` of $\$25.00$, you have a hard ceiling that overrides Kelly. On a $\$200$ bankroll, this limits you to $12.5\%$ of your total funds per trade, regardless of how "sure" the bet is. This is a great safety net against "Black Swan" weather events.
* **Edge Threshold:** An `ENTRY_THRESHOLD` of $15\%$ is quite high. This means you are only swinging at "fat pitches" where your model significantly disagrees with the market. You won't trade often, but your win rate should theoretically be higher.

---

## 3. Logic & Execution Check

| Feature | Logic | Status |
| :--- | :--- | :--- |
| **Edge Calculation** | $Edge = Forecast - Price$ | **Correct** |
| **Odds Calculation** | $b = (1 / Price) - 1$ | **Correct** |
| **Time Horizon** | Sigma increases with days | **Smart** |
| **Exit Logic** | Closes if edge < 5% | **Prudent** |
| **Minimum Size** | $5.0 USDC | **Practical** (avoids dust) |

---

## 4. Potential Areas for Improvement
While the code is solid, consider these refinements for a production bot:

* **Fat-Tail Risk:** Real-world weather errors sometimes have "fresher" tails than a Normal Distribution (extreme outliers). You might consider using a **Student’s t-distribution** or slightly increasing $\sigma$ if extreme weather alerts (hurricanes, heat domes) are active.
* **Market Impact/Slippage:** The Kelly calculation assumes you can get your full position at `market_price`. On Polymarket, if liquidity is thin, buying $\$25$ worth of shares might move the price from $0.40$ to $0.45$, instantly eating into your $15\%$ edge.
* **Bankroll Awareness:** Your `kelly_position_size` takes a `bankroll` argument. Ensure your main loop passes the *available* USDC, or the *total net worth* (USDC + current positions), depending on how aggressive you want to be.

**Would you like me to help you write a backtesting script to see how these Sigma values would have performed against historical NWS weather data?**
