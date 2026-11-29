import React, { Suspense, lazy, useState, useEffect, useRef, useCallback } from 'react';
import { Routes, Route, useLocation, Navigate } from 'react-router-dom';
import { Navbar, CITIES } from './components/layout/Navbar';
import { AQIDashboard } from './components/aqi/AQIDashboard';
import { api } from './services/api';
import {
  ChatMessage,
  CommunityReport,
  CurrentAQI,
  ForecastData,
  IndoorGuidance,
  RouteComparison,
  RoutinePlan,
  SensitivityLevel,
} from './types';
import { Shield } from 'lucide-react';

const ForecastView = lazy(() =>
  import('./components/forecast/ForecastView').then((m) => ({ default: m.ForecastView }))
);
const DailyRoutinePlanner = lazy(() =>
  import('./components/recommendations/DailyRoutinePlanner').then((m) => ({
    default: m.DailyRoutinePlanner,
  }))
);
const IndoorAdvisor = lazy(() =>
  import('./components/indoor/IndoorAdvisor').then((m) => ({ default: m.IndoorAdvisor }))
);
const EcoCommutePlanner = lazy(() =>
  import('./components/transport/EcoCommutePlanner').then((m) => ({
    default: m.EcoCommutePlanner,
  }))
);
const CommunityHazardMap = lazy(() =>
  import('./components/community/CommunityHazardMap').then((m) => ({
    default: m.CommunityHazardMap,
  }))
);
const EnvironmentalImpactTracker = lazy(() =>
  import('./components/impact/EnvironmentalImpactTracker').then((m) => ({
    default: m.EnvironmentalImpactTracker,
  }))
);
const AboutPlatform = lazy(() =>
  import('./components/about/AboutPlatform').then((m) => ({ default: m.AboutPlatform }))
);
const AICopilotDrawer = lazy(() =>
  import('./components/assistant/AICopilotDrawer').then((m) => ({
    default: m.AICopilotDrawer,
  }))
);

function RouteLoadingFallback() {
  return (
    <div
      className="flex flex-col items-center justify-center min-h-[360px] text-slate-400 gap-4"
      role="status"
      aria-live="polite"
    >
      <div className="relative w-11 h-11">
        <div className="absolute inset-0 rounded-full border-2 border-emerald-500/20" />
        <div className="absolute inset-0 rounded-full border-2 border-emerald-400 border-t-transparent animate-spin" />
      </div>
      <p className="text-xs font-semibold tracking-wide uppercase text-slate-400 animate-pulse">
        Loading Module...
      </p>
    </div>
  );
}

export function App() {
  const location = useLocation();
  const [selectedCityName, setSelectedCityName] = useState(CITIES[0].name);
  const [sensitivity, setSensitivity] = useState<SensitivityLevel>('ASTHMATIC');

  // Selected City coordinates
  const currentCity = CITIES.find((c) => c.name === selectedCityName) || CITIES[0];

  // Core Data State
  const [currentAQI, setCurrentAQI] = useState<CurrentAQI | null>(null);
  const [forecast, setForecast] = useState<ForecastData | null>(null);
  const [routine, setRoutine] = useState<RoutinePlan | null>(null);
  const [indoorGuidance, setIndoorGuidance] = useState<IndoorGuidance | null>(null);
  const [routeComparison, setRouteComparison] = useState<RouteComparison | null>(null);
  const [communityReports, setCommunityReports] = useState<CommunityReport[]>([]);

  // Loading flags
  const [loadingAQI, setLoadingAQI] = useState(false);
  const [loadingForecast, setLoadingForecast] = useState(false);
  const [loadingRoutine, setLoadingRoutine] = useState(false);
  const [loadingIndoor, setLoadingIndoor] = useState(false);
  const [loadingTransport, setLoadingTransport] = useState(false);
  const [loadingCommunity, setLoadingCommunity] = useState(false);

  // Error / Unavailable states
  const [routineError, setRoutineError] = useState<string | null>(null);
  const [indoorError, setIndoorError] = useState<string | null>(null);
  const [transportError, setTransportError] = useState<string | null>(null);
  const cityRequestIdRef = useRef(0);
  const indoorCityLoadedRef = useRef<string | null>(null);
  const transportCityLoadedRef = useRef<string | null>(null);

  // AI Assistant Drawer State
  const [isAssistantOpen, setIsAssistantOpen] = useState(false);
  const [chatLoading, setChatLoading] = useState(false);
  const [chatMessages, setChatMessages] = useState<ChatMessage[]>([
    {
      id: 'init-1',
      sender: 'assistant',
      text: 'Hello! I am AirGuard Copilot. I can evaluate your respiratory risk, advise on certified N95 respirators, and schedule safe outdoor activity windows grounded in live atmospheric measurements.',
      timestamp: new Date().toISOString(),
    },
  ]);

  // Initial Data Fetch when City changes
  const loadCityData = useCallback(async () => {
    const requestId = ++cityRequestIdRef.current;
    setLoadingAQI(true);
    setLoadingForecast(true);
    setLoadingCommunity(true);
    // Reset city-dependent downstream models so they re-evaluate with fresh city coordinates
    setRoutine(null);
    setRoutineError(null);
    setIndoorGuidance(null);
    setIndoorError(null);
    setRouteComparison(null);
    setTransportError(null);
    indoorCityLoadedRef.current = null;
    transportCityLoadedRef.current = null;

    try {
      const [aqiRes, forecastRes, reportsRes] = await Promise.allSettled([
        api.getCurrentAQI(currentCity.lat, currentCity.lon),
        api.getForecast(currentCity.lat, currentCity.lon),
        api.getCommunityReports(currentCity.lat, currentCity.lon),
      ]);

      if (requestId !== cityRequestIdRef.current) return;

      if (aqiRes.status === 'fulfilled') {
        setCurrentAQI(aqiRes.value);
      } else {
        setCurrentAQI(null);
        console.error('Error fetching current AQI:', aqiRes.reason);
      }

      if (forecastRes.status === 'fulfilled') {
        setForecast(forecastRes.value);
      } else {
        setForecast(null);
        console.error('Error fetching forecast:', forecastRes.reason);
      }

      if (reportsRes.status === 'fulfilled') {
        setCommunityReports(reportsRes.value.reports);
      } else {
        console.error('Error fetching community reports:', reportsRes.reason);
      }
    } finally {
      if (requestId === cityRequestIdRef.current) {
        setLoadingAQI(false);
        setLoadingForecast(false);
        setLoadingCommunity(false);
      }
    }
  }, [currentCity.lat, currentCity.lon]);

  useEffect(() => {
    loadCityData();
  }, [loadCityData]);

  // Keyboard shortcuts: Cmd/Ctrl+K toggles AI Copilot, Escape closes it
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setIsAssistantOpen((prev) => !prev);
      } else if (e.key === 'Escape' && isAssistantOpen) {
        setIsAssistantOpen(false);
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [isAssistantOpen]);

  // Handlers
  const handleGenerateRoutine = async (activities: string[]) => {
    setLoadingRoutine(true);
    setRoutineError(null);
    try {
      const res = await api.getDailyRoutine(
        currentCity.lat,
        currentCity.lon,
        sensitivity,
        activities
      );
      setRoutine(res);
    } catch (err) {
      console.error('Failed to generate daily routine:', err);
      setRoutine(null);
      setRoutineError('Unable to reach atmospheric forecast service for routine planning.');
    } finally {
      setLoadingRoutine(false);
    }
  };

  const handleCalculateIndoor = useCallback(async (roomSqft: number, hasHepa: boolean) => {
    setLoadingIndoor(true);
    setIndoorError(null);
    try {
      const res = await api.getIndoorGuidance(
        currentCity.lat,
        currentCity.lon,
        roomSqft,
        hasHepa
      );
      setIndoorGuidance(res);
    } catch (err) {
      console.error('Failed to calculate indoor guidance:', err);
      setIndoorGuidance(null);
      setIndoorError('Live outdoor particulate telemetry is currently unavailable.');
    } finally {
      setLoadingIndoor(false);
    }
  }, [currentCity.lat, currentCity.lon]);

  const handleCompareRoutes = useCallback(async (origin: string, destination: string) => {
    setLoadingTransport(true);
    setTransportError(null);
    try {
      const res = await api.compareRoutes(
        currentCity.lat,
        currentCity.lon,
        currentCity.lat + 0.05,
        currentCity.lon + 0.08,
        origin,
        destination
      );
      setRouteComparison(res);
    } catch (err) {
      console.error('Failed to compare routes:', err);
      setRouteComparison(null);
      setTransportError('Live ambient AQI telemetry is currently unavailable for route exposure scoring.');
    } finally {
      setLoadingTransport(false);
    }
  }, [currentCity.lat, currentCity.lon]);

  // Lazy load Indoor & Transport when routes are visited or city changes while on those routes
  useEffect(() => {
    if (location.pathname === '/indoor' && indoorCityLoadedRef.current !== selectedCityName) {
      indoorCityLoadedRef.current = selectedCityName;
      handleCalculateIndoor(400, true);
    } else if (location.pathname === '/transport' && transportCityLoadedRef.current !== selectedCityName) {
      transportCityLoadedRef.current = selectedCityName;
      handleCompareRoutes('Central Station', 'Business District');
    } else if (location.pathname === '/advisor') {
      setIsAssistantOpen(true);
    }
  }, [location.pathname, selectedCityName, handleCalculateIndoor, handleCompareRoutes]);

  const handleSubmitReport = async (reportData: {
    title: string;
    description: string;
    category: string;
    severity: number;
    latitude: number;
    longitude: number;
    reporter_name: string;
  }) => {
    try {
      const newReport = await api.submitCommunityReport(reportData);
      setCommunityReports((prev) => [newReport, ...prev]);
    } catch (err) {
      console.error('Failed to submit report:', err);
    }
  };

  const handleUpvoteReport = async (reportId: string) => {
    try {
      const res = await api.upvoteReport(reportId);
      setCommunityReports((prev) =>
        prev.map((r) =>
          r.id === reportId ? { ...r, upvotes_count: res.upvotes_count, status: res.status } : r
        )
      );
    } catch (err) {
      console.error('Failed to upvote report:', err);
    }
  };

  // Safely extract active verified AQI for global consistency across components
  const resolvedAQI =
    typeof currentAQI?.aqi_us === 'number'
      ? currentAQI.aqi_us
      : typeof currentAQI?.us_epa_model_proxy?.proxy_index === 'number'
      ? currentAQI.us_epa_model_proxy.proxy_index
      : typeof currentAQI?.cpcb_model_proxy?.proxy_index === 'number'
      ? currentAQI.cpcb_model_proxy.proxy_index
      : null;

  const handleSendMessage = async (text: string) => {
    const userMsg: ChatMessage = {
      id: `user-${Date.now()}`,
      sender: 'user',
      text,
      timestamp: new Date().toISOString(),
    };
    setChatMessages((prev) => [...prev, userMsg]);
    setChatLoading(true);

    try {
      const categoryValue =
        currentAQI?.category ||
        currentAQI?.us_epa_model_proxy?.category ||
        currentAQI?.cpcb_model_proxy?.category ||
        'Moderate';

      const dominantPollutant =
        currentAQI?.dominant_pollutant ||
        currentAQI?.us_epa_model_proxy?.dominant_pollutant ||
        currentAQI?.cpcb_model_proxy?.dominant_pollutant ||
        'pm2_5';

      const res = await api.sendChatMessage(
        text,
        currentCity.lat,
        currentCity.lon,
        sensitivity,
        resolvedAQI,
        categoryValue,
        dominantPollutant,
        currentCity.name
      );
      const botMsg: ChatMessage = {
        id: `bot-${Date.now()}`,
        sender: 'assistant',
        text: res.reply,
        timestamp: new Date().toISOString(),
        model_provider: res.model_provider,
      };
      setChatMessages((prev) => [...prev, botMsg]);
    } catch (err) {
      const botErr: ChatMessage = {
        id: `bot-${Date.now()}`,
        sender: 'assistant',
        text: 'I encountered an issue querying the atmospheric copilot. Please verify your connection.',
        timestamp: new Date().toISOString(),
      };
      setChatMessages((prev) => [...prev, botErr]);
    } finally {
      setChatLoading(false);
    }
  };

  return (
    <div className="min-h-screen bg-midnight-950 text-slate-100 flex flex-col font-sans relative selection:bg-emerald-500/25 selection:text-emerald-200">
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:fixed focus:top-3 focus:left-3 focus:z-50 focus:px-4 focus:py-2 focus:rounded-xl focus:bg-emerald-400 focus:text-midnight-950 focus:font-bold focus:text-xs focus:shadow-lg"
      >
        Skip to main content
      </a>

      {/* Liquid Glass Ambient Background Layers */}
      <div className="bg-liquid-mesh" aria-hidden="true" />
      <div className="bg-liquid-grid" aria-hidden="true" />

      {/* Primary Floating Navigation */}
      <Navbar
        selectedCity={selectedCityName}
        setSelectedCity={setSelectedCityName}
        sensitivity={sensitivity}
        setSensitivity={setSensitivity}
        onOpenAssistant={() => setIsAssistantOpen(true)}
      />

      {/* Main Content Area */}
      <main id="main-content" className="flex-1 max-w-7xl w-full mx-auto px-4 sm:px-6 lg:px-8 py-8 relative z-10">
        <Suspense fallback={<RouteLoadingFallback />}>
          <Routes>
            {/* Module 1: Air Quality Dashboard */}
            <Route
              path="/"
              element={
                <AQIDashboard
                  data={currentAQI}
                  loading={loadingAQI}
                  onRefresh={loadCityData}
                />
              }
            />

            {/* Module 3: Pollution Forecast */}
            <Route
              path="/forecast"
              element={<ForecastView forecast={forecast} loading={loadingForecast} />}
            />

            {/* Module 5: Personalized Daily Routine Planner */}
            <Route
              path="/planner"
              element={
                <DailyRoutinePlanner
                  routine={routine}
                  loading={loadingRoutine}
                  error={routineError}
                  sensitivity={sensitivity}
                  onGenerate={handleGenerateRoutine}
                />
              }
            />

            {/* Module 6: Indoor Air Quality Guide */}
            <Route
              path="/indoor"
              element={
                <IndoorAdvisor
                  guidance={indoorGuidance}
                  loading={loadingIndoor}
                  error={indoorError}
                  onCalculate={handleCalculateIndoor}
                />
              }
            />

            {/* Module 7: Sustainable Alternatives / Eco-Commute */}
            <Route
              path="/transport"
              element={
                <EcoCommutePlanner
                  comparison={routeComparison}
                  loading={loadingTransport}
                  error={transportError}
                  onCompare={handleCompareRoutes}
                />
              }
            />

            {/* Module 2: Location Search and Pollution Hazard Map */}
            <Route
              path="/map"
              element={
                <CommunityHazardMap
                  reports={communityReports}
                  loading={loadingCommunity}
                  userLat={currentCity.lat}
                  userLon={currentCity.lon}
                  onSubmitReport={handleSubmitReport}
                  onUpvote={handleUpvoteReport}
                />
              }
            />

            {/* Module 8: Environmental Impact Tracker */}
            <Route path="/impact" element={<EnvironmentalImpactTracker />} />

            {/* Module 9: About and Developer Information */}
            <Route path="/about" element={<AboutPlatform />} />

            {/* Fallback to Dashboard */}
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </Suspense>
      </main>

      {/* Module 4: Floating AI Environmental Advisor Copilot */}
      {isAssistantOpen && (
        <Suspense fallback={null}>
          <AICopilotDrawer
            isOpen={isAssistantOpen}
            onClose={() => setIsAssistantOpen(false)}
            messages={chatMessages}
            loading={chatLoading}
            onSendMessage={handleSendMessage}
            currentAQI={resolvedAQI}
            sensitivity={sensitivity}
          />
        </Suspense>
      )}

      {/* Liquid Glass Footer */}
      <footer className="relative z-10 border-t border-white/[0.06] bg-midnight-950/60 backdrop-blur-xl py-6 text-center text-xs text-slate-400">
        <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 flex flex-col sm:flex-row items-center justify-between gap-4">
          <div className="flex items-center gap-2.5">
            <div className="w-5 h-5 rounded-md bg-emerald-500/10 border border-emerald-500/30 flex items-center justify-center text-emerald-400">
              <Shield className="w-3 h-3" />
            </div>
            <p className="text-slate-300 font-medium">
              AirGuard AI — Urban Environmental Intelligence Platform
            </p>
          </div>
          <div className="flex items-center gap-4 text-slate-400 text-[11px]">
            <span className="flex items-center gap-1.5">
              <span className="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse" />
              Live CAMS & Open-Meteo Telemetry
            </span>
            <span className="text-slate-600">•</span>
            <span className="text-emerald-400 font-medium">Zero-Fabrication Guarantee</span>
          </div>
        </div>
      </footer>
    </div>
  );
}

export default App;
