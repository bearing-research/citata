import pytest

from citata.normalize import chinese, chinese_for_dictionary, for_language, label


@pytest.mark.parametrize(
    ("text", "normal"),
    [
        ("保存十年", "保存10年"),
        ("保存10年", "保存10年"),
        ("五年内缴足", "5年内缴足"),
        ("十年以上", "10年以上"),
        ("三个月", "3个月"),
        ("二〇二四年", "2024年"),
        ("第一百二十三条", "第123条"),
        ("第二人民医院", "第2人民医院"),  # no space before a character that may begin a word
        ("第一时间", "第1时间"),
        ("百分之二十五", "25%"),
        ("百分之十点五", "10.5%"),
        ("零点五倍", "0.5倍"),
        ("税率为25％", "税率为25%"),  # full width, by NFKC
        ("处五万元以上二十万元以下罚款", "处5万元以上20万元以下罚款"),  # amounts keep 万
        ("三亿元", "3亿元"),
        ("记帐凭证和会计帐簿", "记账凭证和会计账簿"),
        ("ＡＢＣ１２", "ABC12"),
    ],
)
def test_chinese_normalising(text, normal):
    assert chinese(text) == normal


@pytest.mark.parametrize(
    ("text", "normal"),
    [
        ("五年内缴足", "5年 内缴足"),  # the space keeps 年 from joining 内 in a dictionary tokenizer
        ("5年内缴足", "5年 内缴足"),
        ("十年以上", "10年 以上"),
        ("处5万元以上", "处5万元 以上"),
        ("第二人民医院", "第2人民医院"),  # no space before a character that may begin a word
        ("保存十年", "保存10年"),
    ],
)
def test_dictionary_tokenizers_get_a_space_after_a_joining_measure_word(text, normal):
    assert chinese_for_dictionary(text) == normal


@pytest.mark.parametrize(
    "word", ["一般", "统一", "十分重要", "万一", "唯一", "一些", "十百年", "统一名称", "同一项目", "上一年度", "万元"]
)
def test_numerals_that_count_nothing_are_left_alone(word):
    assert chinese(word) == word


def test_only_chinese_is_normalised():
    zh = ("zh", "zh-Hans", "ZH", "zh_CN")
    assert {for_language(x)("十年") for x in zh} == {"10年"}
    assert {label(x) for x in zh} == {label(x, "cjk_bigram") for x in zh} == {"zh/1"}
    assert label("zh", "pdb:jieba") == "zh/1/split" and for_language("zh", "pdb:jieba") is chinese_for_dictionary
    assert for_language("zh", "bm25:cjk_bigram") is chinese and label("zh", "bm25:cjk_bigram") == "zh/1"
    assert for_language("zh", "bm25:jieba") is chinese_for_dictionary
    assert for_language("zh", "pg:zhparser") is chinese_for_dictionary
    assert for_language("en")("ＡＢ 十年") == "ＡＢ 十年" and label("en") == ""
    assert for_language("ja")("十年") == "十年"
