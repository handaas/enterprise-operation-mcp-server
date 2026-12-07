import json
import os
from hashlib import md5
from typing import Annotated, Any
import requests
from mcp.server.fastmcp import FastMCP
from dotenv import load_dotenv
from pydantic import Field
import sys
import threading
import time
from requests.adapters import HTTPAdapter

load_dotenv()

mcp = FastMCP("企业经营动态分析", instructions="企业经营动态分析", dependencies=["python-dotenv", "requests"])

INTEGRATOR_ID = os.environ.get("INTEGRATOR_ID")
SECRET_ID = os.environ.get("SECRET_ID")
SECRET_KEY = os.environ.get("SECRET_KEY")

DEFAULT_PRODUCT_QPS = 5.0


def _resolve_product_qps(default: float = DEFAULT_PRODUCT_QPS) -> float:
    raw = os.environ.get("HANDAAS_PRODUCT_QPS")
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
    except ValueError:
        return default
    if val != val or val == float("inf") or val == float("-inf"):
        return default
    return val


_RATE_LIMIT_SLEEP = time.sleep


class _ProductRateLimiter:
    """相同 product_id 的单机频率限制器（默认 5 QPS，不同商品互不阻塞）。"""

    def __init__(self, qps=None, sleep_fn=None):
        self._fixed_qps = qps
        self._sleep = sleep_fn or _RATE_LIMIT_SLEEP
        self._lock = threading.Lock()
        self._next_allowed = {}

    def _qps(self) -> float:
        return _resolve_product_qps() if self._fixed_qps is None else self._fixed_qps

    def acquire(self, product_id: str) -> float:
        qps = self._qps()
        if qps <= 0 or not product_id:
            return 0.0
        interval = 1.0 / qps
        with self._lock:
            now = time.monotonic()
            if len(self._next_allowed) > 1024:
                self._next_allowed = {k: v for k, v in self._next_allowed.items() if v > now}
            scheduled = self._next_allowed.get(product_id, now)
            if scheduled < now:
                scheduled = now
            self._next_allowed[product_id] = scheduled + interval
            wait = scheduled - now
        if wait > 0:
            self._sleep(wait)
        return wait

    def reset(self, product_id=None) -> None:
        with self._lock:
            if product_id is None:
                self._next_allowed.clear()
            else:
                self._next_allowed.pop(product_id, None)


_PRODUCT_RATE_LIMITER = _ProductRateLimiter()


_HTTP_SESSION_LOCK = threading.Lock()
_HTTP_SESSION = None


def _get_http_session():
    global _HTTP_SESSION
    if _HTTP_SESSION is None:
        with _HTTP_SESSION_LOCK:
            if _HTTP_SESSION is None:
                sess = requests.Session()
                adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
                sess.mount("https://", adapter)
                sess.mount("http://", adapter)
                _HTTP_SESSION = sess
    return _HTTP_SESSION


def _is_unpatched_requests_post() -> bool:
    fn = getattr(requests, "post", None)
    return (
        callable(fn)
        and getattr(fn, "__module__", "") == "requests.api"
        and getattr(fn, "__name__", "") == "post"
    )


def _post_gateway(url, **kwargs):
    if not _is_unpatched_requests_post():
        return requests.post(url, **kwargs)
    return _get_http_session().post(url, **kwargs)


def call_api(product_id: str, params: dict) -> dict:
    """
    调用API接口
    
    参数:
      - product_id: 数据产品ID
      - params: 接口参数
    
    返回:
      - 接口返回的JSON数据
    """
    if not params:
        params = {}
    
    if not INTEGRATOR_ID:
        return {"error": "对接器ID不能为空"}
    
    if not SECRET_ID:
        return {"error": "密钥ID不能为空"}
    
    if not SECRET_KEY:
        return {"error": "密钥不能为空"}
    
    if not product_id:
        return {"error": "产品ID不能为空"}
    
    call_params = {
        "product_id": product_id,
        "secret_id": SECRET_ID,
        "params": json.dumps(params, ensure_ascii=False)
    }
    
    # 生成签名
    keys = sorted(list(call_params.keys()))
    params_str = ""
    for key in keys:
        params_str += str(call_params[key])
    params_str += SECRET_KEY
    sign = md5(params_str.encode("utf-8")).hexdigest()
    call_params["signature"] = sign
    
    # 调用API
    url = f'https://console.handaas.com/api/v1/integrator/call_api/{INTEGRATOR_ID}'
    try:
        _PRODUCT_RATE_LIMITER.acquire(product_id)
        response = _post_gateway(url, data=call_params, timeout=30)
        if response.status_code == 200:
            try:
                response_json = response.json()
            except ValueError:
                return "查询失败：上游返回非 JSON 响应"
            if not isinstance(response_json, dict):
                return "查询失败：上游返回非对象响应"
            return response_json.get("data", None) or response_json.get("msgCN", None) or response_json
        else:
            return f"接口调用失败，状态码：{response.status_code}"
    except requests.Timeout:
        return "查询失败：上游请求超时"
    except Exception:
        return "查询失败"


def _pagination_error(page_index: Any, page_size: Any, maximum: int = 50) -> dict | None:
    if isinstance(page_index, bool) or not isinstance(page_index, int) or page_index < 1:
        return {"error": "pageIndex 必须为大于等于 1 的整数", "parameter": "pageIndex"}
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= maximum:
        return {"error": f"pageSize 必须为 1 到 {maximum} 之间的整数", "parameter": "pageSize"}
    return None
    
@mcp.tool()
def operation_insight_product_tags(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是根据输入的企业基本信息（如企业名称、注册号、统一社会信用代码或企业ID）以及主体类型枚举，返回该企业的产品标签，用于识别企业产品的特性和类别。此接口可能用于大数据分析系统、商业智能平台或企业内部信息管理系统中，以支持市场分析、竞争对手分析、产品分类管理以及商业决策等场景。通过将企业信息与产品标签关联，可以帮助企业更好地创新产品、优化市场策略，进而提升竞争优势。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    - tagNames: 产品标签 类型：list of string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66c33eff3c0917a9a02feb6f', params)


@mcp.tool()
def operation_insight_company_trends(matchKeyword: str, keywordType: str = None) -> dict:
    """
    根据企业名称/企业ID等企业标识，查询和返回企业近3至12个月的动向标签等数据，包括人员扩张、开设/注销分子公、新增城市、新增融资、异地中标、入选榜单、法人变更、租约临期等企业动向标签数据。此接口可用于市场监测、竞争情报分析、投资跟踪等领域，帮助用户及时掌握企业的最新发展动态，以便提前布局或调整策略。例如，竞争对手可通过该接口监测对手的扩张动向，投资机构可据此跟踪投资企业的运营情况，以评估投资价值和风险。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)

    返回参数:
    - isStaffExpandIn3Month: 是否3个月内人员扩张 类型：int
    - isStaffExpandIn6Month: 是否6个月内人员扩张 类型：int
    - isStaffExpandIn12Month: 是否12个月内人员扩张 类型：int
    - isFoundSubsidiaryIn3Month: 是否3个月内开设子公司 类型：int
    - isCancelSubsidiaryIn3Month: 是否3个月内注销子公司 类型：int
    - isFoundBranchIn3Month: 是否3个月内开设分公司 类型：int
    - isCancelBranchIn3Month: 是否3个月内注销分公司 类型：int
    - isExpandNewCityIn3Month: 是否3个月内新增城市 类型：int
    - isExpandNewCityIn6Month: 是否6个月内新增城市 类型：int
    - isExpandNewCityIn12Month: 是否12个月内新增城市 类型：int
    - isNewFinancingIn3Month: 是否3个月内新增融资 类型：int
    - isNewFinancingIn6Month: 是否6个月内新增融资 类型：int
    - isNewFinancingIn12Month: 是否12个月内新增融资 类型：int
    - isDiffAreaWinBidIn3Month: 是否3个月内异地中标 类型：int
    - isDiffAreaWinBidIn6Month: 是否6个月内异地中标 类型：int
    - isDiffAreaWinBidIn12Month: 是否12个月内异地中标 类型：int
    - isAuthorityListIn6Month: 是否近6个月入选榜单 类型：int
    - isAuthorityListIn12Month: 是否近12个月入选榜单 类型：int
    - isLegalRpAlterIn3Month: 是否近3个月法人变更 类型：int
    - isLegalRpAlterIn6Month: 是否近6个月法人变更 类型：int
    - isLegalRpAlterIn12Month: 是否近12个月法人变更 类型：int
    - nYearLeaseAboutToExpire: 剩余租约年限 类型：int
    - qualificationIn6MonthList: 6个月内的资格列表 类型：list of string
    - qualificationIn12MonthList: 12个月内的资格列表 类型：list of string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('67f3af2fac893a1d33dadebe', params)


@mcp.tool()
def operation_insight_brand_profile(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是提供企业品牌的基本信息，包括品牌发源地、创立年份、所属行业和主营产品，根据输入的企业名称、注册号、统一社会信用代码或企业id进行查询。此接口可用于市场分析、竞争对手调查、企业背景调查等场景，帮助企业、投资者或研究人员快速获取目标企业的品牌概况，从而支持商业决策、品牌合作或投资评估。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    - brandCradleList: 品牌发源地 类型：list of string
    - brandCreateTime: 品牌创立年份 类型：list of dict
    - brandIndustryList: 品牌所属行业 类型：list of string
    - brandProductList: 主营产品 类型：list of string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66c33eff3c0917a9a02feb80', params)


@mcp.tool()
def operation_insight_enterprise_rankings(
    matchKeyword: str,
    keywordType: str = None,
    pageIndex: Annotated[int, Field(ge=1)] = 1,
    pageSize: Annotated[int, Field(ge=1, le=10)] = 10,
) -> dict:
    """
    该接口的功能是查询和返回企业的上榜信息，通过输入企业名称、注册号、统一社会信用代码或企业ID等信息，能够获取榜单总数、榜单信息列表、榜单类型、上榜公司名、榜单名称、排名、发布年份、榜单级别以及发布单位等多维度数据。此接口可用于市场分析、行业研究、投资决策、品牌评估等场景，帮助用户了解企业在行业内的地位和影响力。例如，投资机构可通过该接口筛选出行业内表现优异的企业作为潜在投资对象；企业自身可借此了解自身在行业中的排名变化，以便制定相应的发展战略；行业研究机构也可利用此数据进行市场趋势分析和行业竞争力评估。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)
    - pageIndex: 页码 类型：int - 默认从1开始
    - pageSize: 分页大小 类型：int - 一页最多获取10条数据，范围 1-10

    返回参数:
    - total: 榜单总数 类型：int
    - resultList: 榜单信息列表 类型：list of dict
        - rankingListType: 榜单类型 类型：string - 世界500强榜单，中国500强榜单，民营500强榜单，新经济500强榜单，制造业500强榜单，制造业民营500强榜单
        - rankingListCompanyName: 上榜公司名 类型：string
        - rankingListName: 榜单名称 类型：string
        - rank: 排名 类型：int
        - rankingListYear: 发布年份 类型：int
        - rankingListLevel: 榜单级别 类型：string
        - rankingListInstitution: 发布单位 类型：string
    """
    if error := _pagination_error(pageIndex, pageSize, 10):
        return error

    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
        'pageIndex': pageIndex,
        'pageSize': pageSize,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('67f3be85ac893a1d33dadfbf', params)


@mcp.tool()
def operation_insight_business_scale(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口用于根据企业标识信息（如企业名称、注册号等）获取企业的经营规模相关信息，包括根据算法识别评估的企业人员规模及企业年营业额区间信息。此接口可以快速获取企业的基本经营实力及经营活跃度。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    - enterpriseScale: 人员规模 类型：string
    - annualTurnover: 年营业额 类型：string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('67189489ae286373219cdd32', params)


@mcp.tool()
def operation_insight_fuzzy_search(
    matchKeyword: str,
    pageIndex: Annotated[int, Field(ge=1)] = 1,
    pageSize: Annotated[int, Field(ge=1, le=50)] = 50,
) -> dict:
    """
    该接口的功能是根据提供的企业名称、人名、品牌、产品、岗位等关键词模糊查询相关企业列表。返回匹配的企业列表及其详细信息，用于查找和识别特定的企业信息。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 查询各类信息包含匹配关键词的企业
    - pageIndex: 分页开始位置 类型：int - 默认从1开始
    - pageSize: 分页结束位置 类型：int - 一页最多获取50条数据，范围 1-50

    返回参数:
    - total: 总数 类型：int
    - resultList:查询返回企业信息列表 类型：list of dict:
        - annualTurnover: 年营业额 类型：string
        - formerNames: 曾用名 类型：list of string
        - address: 注册地址 类型：string
        - foundTime: 成立时间 类型：string
        - enterpriseType: 企业主体类型 类型：string
        - legalRepresentative: 法定代表人 类型：string
        - legalRepresentativeId: 法定代表人id 类型：string
        - homepage: 企业官网 类型：string
        - prmtKeys: 推广关键词 类型：list of string
        - operStatus: 企业状态 类型：string
        - logo: 企业logo 类型：string
        - nameId: 企业id 类型：string
        - regCapitalCoinType: 注册资本币种 类型：string
        - regCapitalValue: 注册资本金额 类型：int
        - name: 企业名称 类型：string
        - catchReason: 命中原因 类型：dict
            - catchReason.name: 企业名称 类型：list of string
            - catchReason.formerNames: 曾用名 类型：list of string
            - catchReason.holderList: 股东 类型：list of string
            - catchReason.recruitingName: 招聘岗位 类型：list of string
            - catchReason.address: 地址 类型：list of string
            - catchReason.operBrandList: 品牌 类型：list of string
            - catchReason.goodsNameList: 产品名称 类型：list of string
            - catchReason.phoneList: 固话 类型：list of string
            - catchReason.emailList: 邮箱 类型：list of string
            - catchReason.mobileList: 手机 类型：list of string
            - catchReason.patentNameList: 专利 类型：list of string
            - catchReason.certNameList: 资质证书 类型：list of string
            - catchReason.prmtKeys: 推广关键词 类型：list of string
            - catchReason.socialCreditCode: 统一社会信用代码 类型：list of string
    """
    if error := _pagination_error(pageIndex, pageSize, 50):
        return error

    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'pageIndex': pageIndex,
        'pageSize': pageSize,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('675cea1f0e009a9ea37edaa1', params)


@mcp.tool()
def operation_insight_news_sentiment_stats(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是根据输入的企业标识信息（如名称、注册号等），查询并统计该企业的舆情情感类型，包括消极、中立、积极、和未知四类情感的分布及其趋势变化。该接口主要用于企业的声誉管理和舆情监控，帮助企业了解社会对其的评价和情绪变化趋势，从而在公关、市场策略调整、风险预警等方面进行及时决策。适用场景包括企业需要进行危机公关时，分析特定时期内的舆情变化；或在日常进行品牌形象监控，判断市场对公司行为或决策的反应等。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)

    返回参数:
    - newsSentimentStats: 舆情情感类型统计 类型：dict - neutral：中立，negative：消极，positive：积极，unknown：未知
    - sentimentLabelList: 所有舆情类别列表 类型：list of string - neutral：中立，negative：消极，positive：积极
    - newsSentimentTrend: 舆情趋势 类型：dict
        - month: 月份 类型：string - 格式：yyyy-mm
        - stats: 情感类型 类型：dict - negative：消极，positive：积极
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66b338e274bf098447db7efd', params)


@mcp.tool()
def operation_insight_similar_projects(
    matchKeyword: str,
    pageIndex: Annotated[int, Field(ge=1)] = 1,
    pageSize: Annotated[int, Field(ge=1, le=10)] = 10,
    keywordType: str = None,
) -> dict:
    """
    该接口的功能是根据输入的企业识别信息（如企业名称、注册号、统一社会信用代码或企业id）和主体类型，查询与该企业相关的相似项目信息，并返回这些项目信息的详细描述，包括项目所属企业、最新融资轮次、项目概述及相关图片、企业id、项目名称和相似项目的总数。该接口的场景利用包括企业投资分析、市场竞争分析、公司内部项目管理系统中用于评估企业的项目布局情况或潜在投资机会的探查等，方便使用者掌握企业相关或竞争企业的项目动态。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - pageIndex: 页码 类型：int - 默认从1开始
    - pageSize: 分页大小 类型：int - 一页最多获取10条数据，范围 1-10
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)

    返回参数:
    - resultList: 结果列表 类型：list of dict
        - logo: 项目图片 类型：string
        - fpIntroduction: 项目概述 类型：string
        - nameId: 所属企业id 类型：string
        - projectName: 项目名称 类型：string
        - enterpriseName: 所属企业 类型：string
        - financingSeries: 最新轮次 类型：string
    - total: 总数 类型：int
    """
    if error := _pagination_error(pageIndex, pageSize, 10):
        return error

    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'pageIndex': pageIndex,
        'pageSize': pageSize,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66b0a51fce5e524754b8502d', params)


@mcp.tool()
def operation_insight_tax_qualifications(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口用于查询企业的税务资质信息，通过输入企业名称、注册号、统一社会信用代码或企业id来获取企业的税务资质详细资料, 例如纳税人识别号、纳税人名称、资质全称等。此接口主要用于企业在进行合规审查、税务申报或者与政府机构进行必要资质验证时的场景，以确保企业提交的信息准确无误，符合相关的法律要求和税务规定。


    请求参数:
    - matchKeyword:  类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType:  类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)

    返回参数:
    - tpQualificationList: 企业税务资质信息 类型：list of dict
        - tpId: 纳税人识别号 类型：string
        - tpName: 纳税人名称 类型：string
        - qualification: 资质全称 类型：string
        - begin: 有效期起 类型：string
        - end: 有效期止 类型：string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66a0f66a5646e2b0fc8ae758', params)


@mcp.tool()
def operation_insight_financing_info(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是根据输入的企业标识信息（如企业名称、注册号、统一社会信用代码或企业ID）及主体类型，查询企业的融资信息，包括融资次数、详细的融资记录、融资金额、融资轮次、融资时间和投资方等。该接口可以用于金融机构、投资公司和企业自身的风控系统，以分析目标企业的融资历史和投资方背景，从而辅助在投资决策、企业评级、风险评估以及市场竞争分析等场景下进行精准的判断和规划。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)

    返回参数:
    - fpFinancingCount: 融资次数 类型：int
    - fpFinancingList: 融资信息 类型：list of dict
        - financingAmount: 融资金额 类型：string
        - financingSeries: 融资轮次 类型：string
        - financingTime: 融资时间 类型：string
        - investorList: 投资方 类型：list of string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66a0f56efc5601eba12cc2e3', params)




# =============================================================================
# 领域深度分析内化增强工具（原实验期跨源验证高价值工具合并入本服务，实现单 MCP 闭环）
# =============================================================================

@mcp.tool()
def operation_insight_enterprise_base_info(keyword: str) -> dict:
    """
    该接口通过输入企业全称查询企业工商信息、企业简介和企业标签，可根据真实返回识别公司是做什么的及其主营方向。如果没有全称则需要先调用关键词模糊查询企业接口进行补全后，再调用该接口。

    参数:
      - keyword: 企业全称 类型：string
    返回值:
      - base_info: 企业工商信息 类型：list of dict:
      - desc: 企业简介 类型：string
      - tag: 企业标签 类型：list of dict:
    """
    try:
        # 调用模糊搜索接口
        enterprise_base_info = call_api("66dbccbec7a7e3460f5e613f", {"matchKeyword": keyword})
        enterprise_desc = call_api("6682b0b370f56cb7d77701e0", {"matchKeyword": keyword})
        enterprise_tag = call_api("669e531ce1fd7bff82321d8d", {"matchKeyword": keyword})

        return {
            "base_info": enterprise_base_info,
            "desc": enterprise_desc,
            "tag": enterprise_tag
        }
    except Exception as e:
        return "查询失败"


@mcp.tool()
def operation_insight_enterprise_holder_info(keyword: str) -> dict:
    """
    该接口通过输入企业全称查询企业控股股东信息。如果没有全称则需要先调用关键词模糊查询企业接口进行补全后，再调用该接口。该信息通过工商信息及旷湖全部数据分析得出。

    参数:
      - keyword: 企业全称 类型：string
    返回值:
      - holderList: 股东列表（工商公示） 类型：list of dict:
        - holderType: 股东类型 类型：string
        - name: 股东名称 类型：string
        - humanId: 人员id 类型：string
        - payAmount: 实缴金额 类型：list of dict:
        - ratio: 持股比例 类型：float
        - subscriptionDetail: 认缴信息 类型：list of dict:
      - stockHolderList：股东列表（最新公示）来自于上市信息 类型：list of dict:
        - entityType: 主体类型 类型：string
        - nameId: 企业id 类型：string
        - name: 企业名称 类型：string
        - shareHolding: 持有金额 类型：int
        - shareHoldingRatio: 持股比例 类型：float
        - shareHoldingType: 持股类型 类型：string
    """
    try:
        # 调用模糊搜索接口
        holder_info = call_api("66b485eadaf8c77fb249a441", {"matchKeyword": keyword})
        return holder_info
    except Exception as e:
        return "查询失败"


@mcp.tool()
def operation_insight_chattel_mortgage(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是查询企业的动产抵押信息，提供有关动产抵押的详细数据，包括抵押的数量、列表信息以及相关主体和债权信息。可能的使用场景包括金融机构在进行信贷审批时评估企业资产负债情况，法律和金融分析师在制作企业信用报告时验证抵押信息，以及企业与合作伙伴在商讨业务合作时提供的资产担保状况核实。通过输入企业的各种标识信息，可以精准获取该企业的动产抵押记录，有助于评估企业的财务稳定性和信用状况。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)

    返回参数:
    - mortgageCount: 动产抵押数量 类型：int
    - mortgageInfoList: 动产抵押列表 类型：list of dict
        - authority: 登记机关 类型：string
        - mortgageId: 登记编号 类型：dict
        - date: 登记日期 类型：string
        - amount: 被担保债权数额 类型：string
        - publicationDate: 公示日期 类型：string
        - term: 债务人履行债务的期限 类型：string
        - type: 种类 类型：string
        - guaranteedCreditorInfo: 被担保主债券信息 类型：dict
        - mortgageeList: 抵押权人信息 类型：list of dict
        - scope: 担保的范围 类型：string
        - identifacationNo: 证件号码 类型：string
        - identificationType: 证件类型 类型：string
        - address: 抵押权人住所地 类型：string
        - amount: 数额 类型：string
        - name: 抵押权人名称 类型：string
        - owner: 所有权或使用权归属 类型：string
        - name: 抵押物名称 类型：string
        - remark: 备注 类型：string
        - detail: 抵押物详情 类型：string - 数量、质量、状况、所在地等情况
        - pawnList: 抵押物信息 类型：list of dict
        - revokeInfo: 注销信息 类型：dict
        - date: 注销日期 类型：string
        - reason: 注销原因 类型：string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66a0e19aa84e3d948a9fc373', params)


@mcp.tool()
def operation_insight_litigation_risk_profile(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是查询企业的法律诉讼风险情况，输出包括法院公告、立案公告、开庭公告、裁判文书、被执行人、失信被执行人和限制高消费等信息，帮助用户评估企业的法律风险状况。该接口可能用于信贷风险评估、投资决策支持、企业合规审核、大数据分析中的舆情监测等场景，在这些场合中，获取企业的法律风险信息可以支持更全面的风险评估和决策过程。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66bb1aa834d3cd3e43928163', params)

if __name__ == "__main__":
    print("正在启动MCP服务...")
    # 解析第一个参数
    if len(sys.argv) > 1:
        start_type = sys.argv[1]
    else:
        start_type = "stdio"

    print(f"启动方式: {start_type}")
    if start_type == "stdio":
        print("正在使用stdio方式启动MCP服务器...")
        mcp.run(transport="stdio")
    if start_type == "sse":
        print("正在使用sse方式启动MCP服务器...")
        mcp.run(transport="sse")
    elif start_type == "streamable-http":
        print("正在使用streamable-http方式启动MCP服务器...")
        mcp.run(transport="streamable-http")
    else:
        print("请输入正确的启动方式: stdio 或 sse 或 streamable-http")
        exit(1)
    