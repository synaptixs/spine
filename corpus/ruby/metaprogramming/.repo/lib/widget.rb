class Widget < Struct.new(:name)
  define_method(:shout) { name }

  def method_missing(name, *args)
    super
  end

  def respond_to_missing?(name, include_private = false)
    true
  end

  def dispatch(action)
    send(:render)
    send(action)
    public_send(:render)
    __send__(:render)
    handler = method(:render)
    handler
    instance_eval("render")
    class_eval <<~RUBY
      def generated
        render
      end
    RUBY
  end

  def render
    "ok"
  end
end

Gadget = Class.new do
  def spin
    render
  end
end

module Concern
  def self.included(base)
    base.class_eval do
      def injected
        render
      end
    end
  end
end
