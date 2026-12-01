# 채팅 → 페이지 자동 이동 (프론트 작업 요청)

백엔드는 채팅 응답의 `metadata.action`에 이동 정보를 담아 보냅니다. 기존 필드(`kind`, `query`)는 그대로이고 **필드만 추가**했으므로, 프론트를 아직 안 고쳐도 기존 버튼은 그대로 동작합니다.

## 1. action 형식

```jsonc
// "주변 약국 찾아줘", "현 위치(건국대학교 서울캠퍼스) 주변 약국 찾아줘"
{ "kind": "pharmacies", "query": "건국대학교 서울캠퍼스",
  "auto_navigate": true,          // 버튼 없이 바로 약국 조회 페이지로 이동
  "auto_search": true,            // 이동 직후 검색 실행
  "search_mode": "current_location", // "current_location" | "query"
  "fallback_query": "건국대학교 서울캠퍼스" } // 위치 권한 거부 시 이 검색어로 검색 (빈 문자열일 수 있음)

// "강남역에 있는 약국 찾아줘" → 장소를 직접 말한 경우
{ "kind": "pharmacies", "query": "강남역", "auto_navigate": true, "auto_search": true,
  "search_mode": "query", "fallback_query": "강남역" }

// "상호작용 그래프 보여줘", "와파린과 이부프로펜 병용금기 그래프 보여줘"
{ "kind": "interactions", "auto_navigate": true, "view": "graph",
  "drug_names": ["와파린", "이부프로펜"] }   // 대화 속 약 + 건강설정 복용약, 최대 10개 (빈 배열 가능)

// "타이레놀이랑 같이 먹어도 돼?" → 그래프 요청 아님: 기존처럼 버튼만
{ "kind": "interactions" }
```

## 2. 채팅 화면: 새 답변을 받으면 자동 이동

**새로 도착한 답변에서만** 이동해야 합니다. 채팅 기록을 다시 불러올 때마다 이동하면 안 됩니다.

```jsx
// 예: ChatPage.jsx — 메시지 전송 응답을 받는 곳
import { useNavigate } from "react-router-dom";

const navigate = useNavigate();

async function onSend(content) {
  const res = await sendMessage(chatId, content);       // 기존 함수
  appendMessage(res);                                   // 기존 로직
  const action = res?.metadata?.action;
  if (action?.auto_navigate) {
    // 답변을 읽을 시간 1초 후 이동 (원하면 0으로)
    setTimeout(() => handleChatAction(action), 1000);
  }
}

function handleChatAction(action) {
  if (action.kind === "pharmacies") {
    navigate("/pharmacies", {                           // ← 실제 약국 페이지 경로로 변경
      state: {
        autoSearch: action.auto_search,
        searchMode: action.search_mode,
        fallbackQuery: action.fallback_query || action.query || "",
      },
    });
  } else if (action.kind === "interactions" && action.view === "graph") {
    navigate("/interaction-graph", {                    // ← 실제 그래프 페이지 경로로 변경
      state: { drugNames: action.drug_names || [], autoRun: true },
    });
  }
}
```

기존 "약국 찾기 / 상호작용 보기" 버튼은 `auto_navigate`가 없는 action(`{kind:"interactions"}`)이나 과거 메시지용으로 남겨 두면 됩니다.

## 3. 약국 조회 페이지: 현재 위치로 바로 검색

```jsx
// 예: PharmacyPage.jsx
import { useLocation } from "react-router-dom";

const { state } = useLocation();
const ranOnce = useRef(false);

useEffect(() => {
  if (!state?.autoSearch || ranOnce.current) return;
  ranOnce.current = true;

  if (state.searchMode === "current_location") {
    searchByCurrentLocation();          // 기존 "현재 위치로 검색" 버튼 onClick과 같은 함수 호출
  } else if (state.fallbackQuery) {
    searchByQuery(state.fallbackQuery); // 기존 "지역 검색" 로직
  }
}, [state]);

// 현재 위치 검색 (기존 함수가 있으면 그대로 사용)
function searchByCurrentLocation() {
  setLoading(true);                     // 검색 버튼이 눌린 상태(로딩)로 표시
  navigator.geolocation.getCurrentPosition(
    ({ coords }) =>
      fetchPharmacies(coords.latitude, coords.longitude), // GET /api/pharmacies?lat=..&lng=..&radius=1000
    () => {
      // 위치 권한 거부/실패 → 채팅에서 말한 장소로 대체 검색
      if (state?.fallbackQuery) searchByQuery(state.fallbackQuery);
      else { setLoading(false); setError("위치 권한을 허용하거나 지역명을 입력해 주세요."); }
    },
    { enableHighAccuracy: true, timeout: 8000 }
  );
}

// 지역명 검색: GET /api/locations?query=... → 첫 결과 좌표로 GET /api/pharmacies
async function searchByQuery(q) {
  const { items } = await api.get(`/api/locations?query=${encodeURIComponent(q)}`);
  if (items?.length) fetchPharmacies(items[0].latitude, items[0].longitude);
}
```

- **위치 권한:** 브라우저 현재 위치는 HTTPS 또는 `localhost`에서만 동작합니다. 시연 PC에서 미리 한 번 허용해 두세요.
- **화면 표시:** 페이지에 "현재 위치 검색" 버튼이 있다면, 자동 검색 중에는 그 버튼을 눌린(활성/로딩) 스타일로 보여주면 됩니다.

## 4. 상호작용 그래프 페이지: 약 목록 미리 채우고 바로 조회

```jsx
// 예: InteractionGraphPage.jsx
const { state } = useLocation();

useEffect(() => {
  if (!state?.autoRun) return;
  const names = state.drugNames || [];
  setSelectedDrugNames(names);          // 입력칸/칩에 미리 표시
  if (names.length) {
    // POST /api/drug-interaction-graph  body: { drug_names: [...] }  (drug_ids와 섞어도 됨, 최대 MAX_DRUGS개)
    loadGraph({ drug_names: names, include_ingredient_nodes: true });
  }
}, [state]);
```

`drug_names`가 비어 있으면 빈 그래프 페이지만 열고, 사용자가 약을 추가하게 두면 됩니다. 채팅 답변에도 그렇게 안내가 나갑니다.

## 5. 확인 방법

1. 채팅에 `주변 약국 찾아줘` 입력 → 약국 페이지로 이동 → 위치 권한 허용 → 목록이 자동으로 표시
2. `현 위치(건국대학교 서울캠퍼스) 주변 약국 찾아주세요` 입력 → 위치 권한을 거부해도 건국대 기준으로 검색
3. `와파린과 이부프로펜 병용금기 그래프 보여줘` 입력 → 그래프 페이지에 두 약이 채워진 상태로 그래프 표시
4. 채팅 기록을 새로고침했을 때 자동 이동이 다시 일어나지 않는지 확인
