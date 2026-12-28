from unittest.mock import patch
import pytest
from ecommerce_agent_platform.interface.web import services as svc
from ecommerce_agent_platform.context.product_research import providers as p


@pytest.mark.parametrize("values,blocked", [([80,80,60,60,30,30],True),([20,20,30,30,50,50],False)])
def test_csv_scoring(values, blocked):
    csv = "类别：所有类别\n\n周,fountain: (美国)\n" + "".join(
        f"{week},{v}\n" for week,v in zip(["2026-01-04","2026-01-11","2026-01-18","2026-01-25","2026-02-01","2026-02-08"],values))
    body = dict(mode="online", keyword="fountain", marketplace="US", trends_csv=csv,
                dimension_scores=dict.fromkeys(("市场需求","趋势","竞争","利润","供应链"),"80"))
    with patch.object(p.GoogleTrendsProvider,"fetch") as google, patch.object(
        p.AmazonSearchCrawler,"search",return_value=[dict(asin="B000TEST01",title="fountain",price="22.00")]
    ) as amazon, patch("ecommerce_agent_platform.interface.web.research_online._lookup_cached_1688_suppliers",return_value=None):
        with pytest.raises(svc.ApiError):
            svc.product_research(dict(body,keyword="other"))
        amazon.assert_not_called()
        result=svc.product_research(body)
        google.assert_not_called()
        amazon.assert_called_once()
    d=result["data"]
    assert d["executed_steps"]==list(range(1,10))
    assert d["trend"]["point_count"]==6
    assert "CSV" in d["steps"][1]["summary"]
    assert "CSV" in svc._render_online_markdown(result,"test")
    assert (d["score"]["total"] is None)==blocked
    if blocked:
        assert d["recommendation"]=="待核实"
