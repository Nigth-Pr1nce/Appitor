import UIKit

/// Image geometry is shared by video, JPEG and inverse touch mapping.
final class MonitorTouchImageView: UIView, UIGestureRecognizerDelegate {
    private let imageView = UIImageView()
    var image: UIImage? { didSet { imageView.image = image; setNeedsLayout() } }
    var videoRenderer: H264VideoRenderer? {
        didSet {
            oldValue?.layer.removeFromSuperlayer()
            if let videoRenderer { layer.addSublayer(videoRenderer.layer) }
            setNeedsLayout()
        }
    }
    var onTouch: ((String, Int, Double, Double) -> Void)?
    var onGesture: (([String: Any]) -> Void)?
    var onZoom: ((CGFloat) -> Void)?
    private var zoom: CGFloat = 1
    private var offset = CGPoint.zero
    private var gestureZoom: CGFloat = 1
    private var gestureOffset = CGPoint.zero
    private var previousScroll = CGPoint.zero
    private var active: [ObjectIdentifier: (Int, CGPoint)] = [:]
    private var nextID = 1
    private var suppressRemoteTouches = false
    private var pinchActive = false
    private var panActive = false

    private var pinchRecognizer: UIPinchGestureRecognizer?
    private var panRecognizer: UIPanGestureRecognizer?

    override init(frame: CGRect) {
        super.init(frame: frame)
        backgroundColor = .black
        clipsToBounds = true
        isMultipleTouchEnabled = true
        imageView.isUserInteractionEnabled = false
        imageView.contentMode = .scaleToFill
        addSubview(imageView)
        let pinch = UIPinchGestureRecognizer(target: self, action: #selector(pinched(_:)))
        let pan = UIPanGestureRecognizer(target: self, action: #selector(panned(_:)))
        pan.minimumNumberOfTouches = 2; pan.maximumNumberOfTouches = 2
        let rightTap = UITapGestureRecognizer(target: self, action: #selector(rightTapped(_:)))
        rightTap.numberOfTouchesRequired = 2
        rightTap.require(toFail: pan)
        rightTap.require(toFail: pinch)
        pinchRecognizer = pinch
        panRecognizer = pan
        let recognizers: [UIGestureRecognizer] = [pinch, pan, rightTap]
        for recognizer in recognizers {
            recognizer.delegate = self
            recognizer.cancelsTouchesInView = true
            addGestureRecognizer(recognizer)
        }
    }
    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }

    override func didMoveToWindow() {
        super.didMoveToWindow()
        if window == nil { cancelActive() }
    }

    private var sourceSize: CGSize { image?.size ?? videoRenderer?.videoSize ?? .zero }
    private var baseSize: CGSize {
        let source = sourceSize
        guard source.width > 0, source.height > 0 else { return bounds.size }
        let ratio = min(bounds.width / source.width, bounds.height / source.height)
        return CGSize(width: source.width * ratio, height: source.height * ratio)
    }
    private var contentRect: CGRect {
        let size = baseSize
        return CGRect(x: (bounds.width - size.width * zoom) / 2 + offset.x,
                      y: (bounds.height - size.height * zoom) / 2 + offset.y,
                      width: size.width * zoom, height: size.height * zoom)
    }
    override func layoutSubviews() {
        super.layoutSubviews()
        clampOffset()
        CATransaction.begin(); CATransaction.setDisableActions(true)
        imageView.frame = contentRect
        videoRenderer?.layer.frame = contentRect
        CATransaction.commit()
    }
    func setZoom(_ value: CGFloat) {
        let value = min(3, max(1, value))
        guard abs(value - zoom) > 0.001 else { return }
        cancelActive()
        zoom = value
        if zoom == 1 { offset = .zero }
        clampOffset(); setNeedsLayout()
    }
    private func clampOffset() {
        let size = baseSize
        let maxX = max(0, (size.width * zoom - bounds.width) / 2)
        let maxY = max(0, (size.height * zoom - bounds.height) / 2)
        offset.x = min(maxX, max(-maxX, offset.x))
        offset.y = min(maxY, max(-maxY, offset.y))
    }
    private func normalized(_ point: CGPoint) -> CGPoint? {
        let rect = contentRect
        guard sourceSize.width > 0, sourceSize.height > 0, rect.width > 0, rect.height > 0, rect.contains(point) else { return nil }
        return CGPoint(x: min(1, max(0, (point.x - rect.minX) / rect.width)),
                       y: min(1, max(0, (point.y - rect.minY) / rect.height)))
    }
    private func cancelActive() {
        for (_, contact) in active { onTouch?("cancel", contact.0, Double(contact.1.x), Double(contact.1.y)) }
        active.removeAll()
    }
    private func beginLocal() {
        cancelActive(); suppressRemoteTouches = true
    }

    @objc private func pinched(_ gesture: UIPinchGestureRecognizer) {
        switch gesture.state {
        case .began:
            beginLocal(); pinchActive = true; gestureZoom = zoom
        case .changed:
            let oldRect = contentRect
            let anchor = gesture.location(in: self)
            let nx = oldRect.width > 0 ? (anchor.x - oldRect.minX) / oldRect.width : 0.5
            let ny = oldRect.height > 0 ? (anchor.y - oldRect.minY) / oldRect.height : 0.5
            zoom = min(3, max(1, gestureZoom * gesture.scale))
            let size = baseSize
            offset = CGPoint(x: anchor.x - nx * size.width * zoom - (bounds.width-size.width*zoom)/2,
                             y: anchor.y - ny * size.height * zoom - (bounds.height-size.height*zoom)/2)
            clampOffset(); setNeedsLayout(); onZoom?(zoom)
        case .ended, .cancelled, .failed: pinchActive = false
        default: break
        }
    }
    @objc private func panned(_ gesture: UIPanGestureRecognizer) {
        let translation = gesture.translation(in: self)
        switch gesture.state {
        case .began:
            beginLocal(); panActive = true; gestureOffset = offset; previousScroll = translation
        case .changed:
            guard !pinchActive else { return }
            if zoom > 1.001 {
                offset = CGPoint(x: gestureOffset.x + translation.x, y: gestureOffset.y + translation.y)
                clampOffset(); setNeedsLayout()
            } else {
                let delta = CGPoint(x: translation.x-previousScroll.x, y: translation.y-previousScroll.y)
                if let point = normalized(gesture.location(in: self)) {
                    onGesture?(["type": "scroll", "deltaX": Double(delta.x) * 3, "deltaY": Double(delta.y) * 3,
                                "x": Double(point.x), "y": Double(point.y)])
                }
                previousScroll = translation
            }
        case .ended, .cancelled, .failed: panActive = false
        default: break
        }
    }
    @objc private func rightTapped(_ gesture: UITapGestureRecognizer) {
        cancelActive()
        if let point = normalized(gesture.location(in: self)) {
            onGesture?(["type": "rightClick", "x": Double(point.x), "y": Double(point.y)])
        }
    }
    func gestureRecognizer(_ gestureRecognizer: UIGestureRecognizer,
                           shouldRecognizeSimultaneouslyWith other: UIGestureRecognizer) -> Bool {
        // Pinch and pan can share two fingers; remote scrolling is suppressed
        // while a pinch is active, avoiding accidental Windows scroll events.
        return gestureRecognizer is UIPinchGestureRecognizer && other is UIPanGestureRecognizer ||
               gestureRecognizer is UIPanGestureRecognizer && other is UIPinchGestureRecognizer
    }
    private var isMultiTouchGestureActive: Bool {
        let pinchState = pinchRecognizer?.state
        let panState = panRecognizer?.state
        let pinching = pinchActive && (pinchState == .began || pinchState == .changed)
        let panning = panActive && (panState == .began || panState == .changed)
        if !pinching { pinchActive = false }
        if !panning { panActive = false }
        return pinching || panning
    }

    override func touchesBegan(_ touches: Set<UITouch>, with event: UIEvent?) {
        if (event?.allTouches?.count ?? touches.count) > 1 {
            cancelActive(); suppressRemoteTouches = true; return
        }
        if !isMultiTouchGestureActive { suppressRemoteTouches = false }
        guard !suppressRemoteTouches else { return }
        for touch in touches {
            guard let point = normalized(touch.location(in: self)) else { continue }
            let id = nextID; nextID = nextID % 10 + 1
            active[ObjectIdentifier(touch)] = (id, point)
            onTouch?("down", id, Double(point.x), Double(point.y))
        }
    }
    override func touchesMoved(_ touches: Set<UITouch>, with event: UIEvent?) {
        guard !suppressRemoteTouches else { return }
        for touch in touches {
            let key = ObjectIdentifier(touch)
            guard let contact = active[key], let point = normalized(touch.location(in: self)) else { continue }
            active[key] = (contact.0, point)
            onTouch?("move", contact.0, Double(point.x), Double(point.y))
        }
    }
    override func touchesEnded(_ touches: Set<UITouch>, with event: UIEvent?) { finish(touches, phase: "up") }
    override func touchesCancelled(_ touches: Set<UITouch>, with event: UIEvent?) { finish(touches, phase: "cancel") }
    private func finish(_ touches: Set<UITouch>, phase: String) {
        for touch in touches {
            let key = ObjectIdentifier(touch)
            guard let contact = active.removeValue(forKey: key) else { continue }
            let point = normalized(touch.location(in: self)) ?? contact.1
            onTouch?(phase, contact.0, Double(point.x), Double(point.y))
        }
    }
}
